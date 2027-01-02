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
	return context.WithValue(context.Background(), remoteFirstKey{}, int64(jumpTo))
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

// A viewer's jump is fetched over several connections, as many as the cap on open streams has free; any other read
// keeps the stream's own one.
func TestAJumpIsFetchedOverTheFreeConnections(t *testing.T) {
	for _, c := range []struct {
		name       string
		ctx        context.Context
		viewer     int64
		maxStreams int
		want       int64
	}{
		{"jump", jumpCtx(), jumpTo, 16, burstConns},
		{"jump, two slots free", jumpCtx(), jumpTo, 3, 2},
		{"jump, no slot free", jumpCtx(), jumpTo, 1, 1},
		{"no jump", context.Background(), 0, 16, 1},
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
			slices.Sort(starts)
			if n := len(starts); len(slices.Compact(starts)) != n {
				t.Errorf("a place was asked for twice: %v", rs.startOffsets())
			}
			waitFor(t, time.Second, "the burst's slots to be free", func() bool { return len(r.sem) <= 1 })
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
	if got := len(rs.startOffsets()) - before; got < burstConns {
		t.Errorf("%d requests", got)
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
	h.newStream(context.WithValue(context.Background(), remoteFirstKey{}, off+3*w.m.ChunkSize), off, false)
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
	most := func() int64 { return int64(min(burstConns, cap(w.s.remote.sem)-1)) }
	waitFor(t, 2*time.Second, "several requests", func() bool { return w.rs.live.Load() == most() })
	w.rs.stopAt.Store(0)
	if r := <-done; r.err != 0 || !bytes.Equal(r.b, w.data[off+100:off+100+4096]) {
		t.Fatalf("errno %v", r.err)
	}
}
