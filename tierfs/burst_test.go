package tierfs

import (
	"bytes"
	"context"
	"slices"
	"testing"
	"time"

	"github.com/zeebo/blake3"
)

const (
	burstChunk = 3 << 20 // a chunk is more than one request
	burstSize  = 6 * burstChunk
	jumpTo     = 4 * burstChunk // the next jump point
)

// burstSetup is a remote with room for a burst and a verified stream from its start, made for a read up to viewer.
func burstSetup(t *testing.T, viewer int64, mod func(*rangeServer, *RemoteConfig, *chunkCheck)) (*rangeServer, *Remote, *stream) {
	t.Helper()
	data := randomData(burstSize, 23)
	rs := newRangeServer(t, data)
	ck := &chunkCheck{size: burstChunk}
	for off := 0; off < burstSize; off += burstChunk {
		ck.sums = append(ck.sums, blake3.Sum256(data[off:off+burstChunk]))
	}
	r := newTestRemote(t, rs, func(c *RemoteConfig) {
		c.MaxStreams = 16
		c.ReadAhead = 32 << 20
		c.IdleTimeout = 20 * time.Second // a stream may wait for its reader on a slow machine
		if mod != nil {
			mod(rs, c, ck)
		}
	})
	s := r.startStream("x", testRemote, 0, burstSize, ck, false, nil, viewer)
	t.Cleanup(s.Close)
	return rs, r, s
}

// jumpCtx marks a viewer's read: nothing is served before the remote is verified up to the next jump point.
func jumpCtx() context.Context {
	return jumpUpTo(jumpTo)
}

func jumpUpTo(through int64) context.Context {
	return context.WithValue(context.WithValue(context.Background(), remoteFirstKey{}, through), burstKey{}, true)
}

// wholeIsRight reads the stream from start to end, first like ctx says.
func wholeIsRight(t *testing.T, ctx context.Context, rs *rangeServer, s *stream) {
	t.Helper()
	p := make([]byte, 64<<10)
	for off := int64(0); off < burstSize; off += int64(len(p)) {
		if err := s.readAt(ctx, p, off); err != nil || !bytes.Equal(p, rs.data[off:off+int64(len(p))]) {
			t.Fatalf("at %d: err %v, or wrong bytes", off, err)
		}
	}
}

// A viewer's jump is fetched over several connections, half of what the cap on open streams has free; any other read
// keeps the stream's own one.
func TestAJumpIsFetchedOverTheFreeConnections(t *testing.T) {
	for _, c := range []struct {
		name       string
		ctx        context.Context
		viewer     int64
		maxStreams int
		want       int64
		reqs       int
	}{
		{"jump", jumpCtx(), jumpTo, 16, burstConns, 12},
		{"jump, three slots free", jumpCtx(), jumpTo, 4, 2, 12},
		{"jump, two slots free", jumpCtx(), jumpTo, 3, 1, 1}, // half of them is one
		{"jump, one slot free", jumpCtx(), jumpTo, 2, 1, 1},  // 2 MiB requests in a row are slower than the stream's own one
		{"jump, no slot free", jumpCtx(), jumpTo, 1, 1, 1},
		{"no jump", context.Background(), 0, 16, 1, 1},
	} {
		t.Run(c.name, func(t *testing.T) {
			rs, r, s := burstSetup(t, c.viewer, func(rs *rangeServer, rc *RemoteConfig, _ *chunkCheck) {
				rc.MaxStreams = c.maxStreams
				rs.stopAt.Store(1) // every connection is open and brings nothing yet
			})
			done := make(chan error, 1)
			go func() { done <- s.readAt(c.ctx, make([]byte, 5000), 100) }()
			time.Sleep(400 * time.Millisecond)
			got := rs.live.Load()
			rs.stopAt.Store(0)
			if err := <-done; err != nil {
				t.Fatal(err)
			}
			if got != c.want {
				t.Errorf("%d requests at once, want %d", got, c.want)
			}
			wholeIsRight(t, c.ctx, rs, s)
			starts := rs.startOffsets()
			if len(starts) != c.reqs {
				t.Errorf("%d requests, want %d", len(starts), c.reqs)
			}
			slices.Sort(starts)
			if n := len(starts); len(slices.Compact(starts)) != n {
				t.Errorf("a place was asked for twice: %v", rs.startOffsets())
			}
			waitFor(t, time.Second, "every slot to be free", func() bool { return len(r.sem) == 0 })
		})
	}
}

// A jump to a place ahead of a stream that is open already, and idle.
func TestAJumpOnAnOpenStreamIsABurst(t *testing.T) {
	rs, _, s := burstSetup(t, 0, func(_ *rangeServer, rc *RemoteConfig, _ *chunkCheck) { rc.ReadAhead = burstChunk })
	waitFor(t, 2*time.Second, "a full read-ahead", func() bool { s.mu.Lock(); defer s.mu.Unlock(); return s.end == burstChunk })
	before := len(rs.startOffsets())
	if err := s.readAt(jumpCtx(), make([]byte, 5000), burstChunk+100); err != nil {
		t.Fatal(err)
	}
	got := rs.startOffsets()[before:]
	if len(got) < burstConns || slices.Min(got) != 2*burstChunk { // chunk 1 comes with the open request
		t.Errorf("requests start at %v", got)
	}
	wholeIsRight(t, context.Background(), rs, s)
}

// What a burst brings wrong, or not at all, the stream fetches again by itself.
func TestABurstsBadPartIsFetchedAgain(t *testing.T) {
	const bad = 2 * burstChunk
	for name, mod := range map[string]func(*rangeServer, *RemoteConfig, *chunkCheck){
		"wrong bytes": func(rs *rangeServer, _ *RemoteConfig, _ *chunkCheck) { rs.zero(bad, bad+4096, 1) },
		"zeros, no hash yet": func(rs *rangeServer, _ *RemoteConfig, ck *chunkCheck) {
			ck.pending, ck.sums = true, nil
			rs.zero(bad, bad+1<<20, 1)
		},
		"refused":  func(rs *rangeServer, _ *RemoteConfig, _ *chunkCheck) { rs.failFirst.Store(3) },
		"cut off":  func(rs *rangeServer, _ *RemoteConfig, _ *chunkCheck) { rs.cutFirst.Store(3) },
		"no reply": func(rs *rangeServer, _ *RemoteConfig, _ *chunkCheck) { rs.hangAt.Store(burstPart) },
		"refused, no hash yet": func(rs *rangeServer, _ *RemoteConfig, ck *chunkCheck) {
			ck.pending, ck.sums = true, nil
			rs.failFirst.Store(3)
			var used []*[]byte // what a failed request leaves in its buffer is another chunk's bytes
			for range 8 {
				b := getBuf(burstChunk)
				copy(*b, randomData(burstChunk, 99))
				used = append(used, b)
			}
			for _, b := range used {
				chunkPool.Put(b)
			}
		},
	} {
		t.Run(name, func(t *testing.T) {
			rs, _, s := burstSetup(t, jumpTo, mod)
			wholeIsRight(t, jumpCtx(), rs, s)
		})
	}
}

func TestAClosedStreamEndsItsBurst(t *testing.T) {
	rs, r, s := burstSetup(t, jumpTo, func(rs *rangeServer, _ *RemoteConfig, _ *chunkCheck) { rs.stopAt.Store(1) })
	defer rs.stopAt.Store(0)
	waitFor(t, 2*time.Second, "the burst", func() bool { return rs.live.Load() == burstConns })
	s.Close()
	waitFor(t, time.Second, "every slot to be free", func() bool { return len(r.sem) == 0 && r.m.ActiveStreams.Load() == 0 })
}

// The handle's new stream knows the jump point before its first request, not only once the read is attached.
func TestAPlayersNewStreamStartsWithTheBurst(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	w.rs.stopAt.Store(off)
	defer w.rs.stopAt.Store(0)
	h.newStream(jumpUpTo(off+3*w.m.ChunkSize), off, false)
	waitFor(t, 2*time.Second, "several requests", func() bool { return w.rs.live.Load() > 1 })
}

// Through the mount's handle: a listed player's first read at a place nobody has fetched.
func TestAPlayersJumpIsABurst(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	w.setCueGap(t, 3*w.m.ChunkSize)
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	w.rs.stopAt.Store(off)
	defer w.rs.stopAt.Store(0)
	done := make(chan readRes, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off+100, 4096); done <- readRes{b, e} }()
	most := func() int64 { return int64(min(burstConns, cap(w.s.remote.sem)/2)) }
	waitFor(t, 2*time.Second, "several requests", func() bool { return w.rs.live.Load() == most() })
	w.rs.stopAt.Store(0)
	if r := <-done; r.err != 0 || !bytes.Equal(r.b, w.data[off+100:off+100+4096]) {
		t.Fatalf("errno %v", r.err)
	}
}

// Three viewers jump together and the third finds one slot free: he goes on alone and has his burst once the others
// are through, not only after his jump.
func TestTheThirdViewersJumpIsABurstLater(t *testing.T) {
	rs, r, third := burstSetup(t, 0, func(_ *rangeServer, rc *RemoteConfig, _ *chunkCheck) { rc.ReadAhead, rc.MaxStreams = burstChunk, 10 })
	waitFor(t, 2*time.Second, "his stream to idle", func() bool { third.mu.Lock(); defer third.mu.Unlock(); return third.end == burstChunk })
	rs.stopAt.Store(1)
	defer rs.stopAt.Store(0) // else a failed test would hang
	rs.slow.Store(int64(3 * time.Millisecond))
	others := []*stream{}
	for _, conns := range []int64{1 + 4, 1 + 4 + 2} { // his own open request; the first finds 8 slots free, the second 3
		s := r.startStream("x", testRemote, 0, burstSize, third.ck, false, nil, jumpTo)
		defer s.Close()
		others = append(others, s)
		waitFor(t, 2*time.Second, "his burst", func() bool { return rs.live.Load() == conns })
	}
	done := make(chan error, 1)
	go func() { done <- third.readAt(jumpUpTo(burstSize), make([]byte, 5000), burstChunk) }()
	time.Sleep(50 * time.Millisecond) // he asked for a burst and got none
	rs.stopAt.Store(0)
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if got := third.conns.Load(); got < 2 {
		t.Errorf("the third viewer's jump had %d connections to the end", got)
	}
	for _, s := range append(others, third) {
		wholeIsRight(t, context.Background(), rs, s)
	}
}

// Five viewers jump together. Nobody waits for a slot, and the slowest is no slower than a viewer without bursts.
func TestFiveViewersJumpTogether(t *testing.T) {
	jump := func(viewers, maxStreams int) (slowest time.Duration) {
		rs, r, first := burstSetup(t, 0, func(rs *rangeServer, rc *RemoteConfig, _ *chunkCheck) {
			rc.MaxStreams = maxStreams
			rs.stopAt.Store(1)
			rs.slow.Store(int64(5 * time.Millisecond))
		})
		defer rs.stopAt.Store(0)
		first.Close()
		waitFor(t, 2*time.Second, "every slot to be free", func() bool { return len(r.sem) == 0 })
		rs.stopAt.Store(0)
		began := time.Now()
		done := make(chan error, viewers)
		streams := []*stream{}
		for range viewers {
			s := r.startStream("x", testRemote, 0, burstSize, first.ck, false, nil, jumpTo)
			defer s.Close()
			streams = append(streams, s)
			go func() { done <- s.readAt(jumpCtx(), make([]byte, 5000), 0) }()
		}
		for range viewers {
			if err := <-done; err != nil {
				t.Fatal(err)
			}
		}
		slowest = time.Since(began)
		for i, s := range streams {
			if d := time.Unix(0, s.slotAt.Load()).Sub(began); d > 100*time.Millisecond {
				t.Errorf("viewer %d waited %v for a slot", i, d)
			}
		}
		return slowest
	}
	alone, five := jump(1, 1), jump(5, 16)
	t.Logf("without a burst %v, slowest of five %v", alone, five)
	if five > alone*11/10 {
		t.Errorf("the slowest of five took %v, without a burst it is %v", five, alone)
	}
}

// A chunk that is bad twice ends the stream, and what its burst still loads gives the slots back at once.
func TestABadChunkEndsTheBurst(t *testing.T) {
	rs, r, s := burstSetup(t, jumpTo, func(rs *rangeServer, rc *RemoteConfig, _ *chunkCheck) {
		rc.Window = 10 * time.Second
		rs.zero(0, 4096, 1000)
		rs.stopAt.Store(burstChunk)
	})
	defer rs.stopAt.Store(0)
	if err := s.readAt(jumpCtx(), make([]byte, 5000), 0); err == nil {
		t.Fatal("a bad chunk was served")
	}
	waitFor(t, 2*time.Second, "every slot to be free", func() bool { return len(r.sem) == 0 })
}

// The promote lists every chunk just before the remote brings it: one burst for the jump, then one request a chunk.
func TestAPromoteJustAheadEndsTheBursts(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	w.s.remote.sem = make(chan struct{}, 16)
	w.setCueGap(t, 2*w.m.ChunkSize)
	h := w.open(t)
	requests := func() int { return len(w.rs.startOffsets()) }
	read := func(k int64, promoteFirst bool) {
		t.Helper()
		off := w.m.HeadLen + k*w.m.ChunkSize
		done := make(chan readRes, 1)
		go func() { b, e := w.readAs(ctxPid(playerPid), h, off+100, 4096); done <- readRes{b, e} }()
		if promoteFirst {
			time.Sleep(100 * time.Millisecond)
			w.promoteChunk(t, off)
		}
		if r := <-done; r.err != 0 || !bytes.Equal(r.b, w.data[off+100:off+100+4096]) {
			t.Fatalf("chunk %d: errno %v", k, r.err)
		}
	}
	w.rs.slow.Store(int64(10 * time.Millisecond)) // 0.6 s for 2 MiB
	for k := int64(4); k < 16; k++ {
		read(k, true)
	}
	n, mib := requests(), w.rs.sent.Load()>>20
	t.Logf("%d requests, %d MiB", n, mib)
	if n > 12+burstConns || mib > 24 {
		t.Errorf("%d requests and %d MiB for 12 chunks of 4 MiB", n, mib)
	}
	w.rs.slow.Store(0)
	for _, k := range []int64{24, 0} { // jumps, ahead and back
		n = requests()
		read(k, false)
		if got := requests() - n; got < 2 {
			t.Errorf("%d requests for the jump to chunk %d", got, k)
		}
	}
}
