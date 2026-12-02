package tierfs

import (
	"context"
	"errors"
	"log"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/hanwen/go-fuse/v2/fuse"
)

// After a remote failure, further mid reads on the same handle fail at once
// for this long instead of each waiting out their own retry window.
const failCooldown = 2 * time.Second

// secondaryKeep is how long a stream that a read moved away from is kept for
// a read that comes back to it. A real seek leaves it unused and it is then
// cancelled, so a stale request does not hold a slot or keep fetching.
var secondaryKeep = time.Second

var errHandleClosed = errors.New("handle closed")

// handle is one open file. It owns the stub descriptor and at most one remote
// stream.
type handle struct {
	srv  *Server
	m    *Manifest
	ck   *chunkCheck
	stub *os.File // current stub fd; swapped by freshStub, guarded by stubMu

	stubMu   sync.RWMutex
	oldStubs []*os.File // fds replaced by freshStub, closed on Release

	mu         sync.Mutex // guards st, st2, lastErr
	st         *stream
	st2        *stream // previous stream, kept so two read positions on one fd do not thrash
	lastErr    error
	lastErrAt0 int64 // start of the chunk the last remote error hit
	lastErrAt  time.Time
	cur        atomic.Pointer[stream] // mirror of st, so close can cancel without mu
	cur2       atomic.Pointer[stream] // mirror of st2
	st2Timer   *time.Timer            // expires st2; guarded by mu
	closed     atomic.Bool
	local      atomic.Int64
	remote     atomic.Int64
	remoteSeen atomic.Bool

	fill    *fillView
	seekMu  sync.Mutex  // SEEK_DATA/SEEK_HOLE move the stub fd offset
	allDone atomic.Bool // manifest removed: the stub is the whole file
	warmed  atomic.Bool // pre-warm want sent
	wantMu  sync.Mutex
	hasWant bool
	lastW   int64
}

// openStub opens the stub by path. The path is a name in an admin-controlled
// directory, but check what it really is: a regular file of the size the
// manifest promises.
func openStub(m *Manifest) (*os.File, error) {
	f, err := os.OpenFile(m.StubPath, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	if fi, err := f.Stat(); err != nil || !fi.Mode().IsRegular() || fi.Size() != m.Size {
		f.Close()
		return nil, errors.New("stub is not a regular file of the manifest's size")
	}
	return f, nil
}

// stubFile returns the current stub fd.
func (h *handle) stubFile() *os.File {
	h.stubMu.RLock()
	defer h.stubMu.RUnlock()
	return h.stub
}

// freshStub returns the stub fd, first reopening the path if it is no longer
// the inode the fd was opened on. The promote can rebuild a damaged stub
// (rename of a new sparse file over the path); the chunks it then lists in the
// fill file are in the new inode, and the old fd would serve its holes as
// zeros. If the path cannot be examined the current fd is kept.
func (h *handle) freshStub() (*os.File, error) {
	cur := h.stubFile()
	fi, err := cur.Stat()
	if err != nil {
		return cur, nil
	}
	pi, err := os.Lstat(h.m.StubPath)
	if err != nil || os.SameFile(fi, pi) {
		return cur, nil
	}
	h.stubMu.Lock()
	defer h.stubMu.Unlock()
	if h.closed.Load() {
		return nil, errHandleClosed
	}
	if h.stub != cur { // another reader already swapped
		return h.stub, nil
	}
	f, err := openStub(h.m)
	if err != nil {
		return nil, err
	}
	// Keep the old fd open: a concurrent reader may still be on it.
	h.oldStubs = append(h.oldStubs, cur)
	h.stub = f
	return f, nil
}

func (s *Server) openHandle(e *entry) (*handle, error) {
	m := e.m
	f, err := openStub(m)
	if err != nil {
		return nil, err
	}
	h := &handle{srv: s, m: m, stub: f, ck: &chunkCheck{base: m.HeadLen, size: m.ChunkSize, sums: e.sums, pending: m.Pending},
		fill: newFillView(filepath.Join(s.cfg.Manifests, m.ID+".fill"))}
	s.m.OpenHandles.Add(1)
	s.ev.Emit(m.ID, "open", 0, 0)
	return h, nil
}

// Read implements fs.FileReader.
func (h *handle) Read(ctx context.Context, dest []byte, off int64) (fuse.ReadResult, syscall.Errno) {
	m := h.m
	segs := Split(m.Size, m.HeadLen, m.TailLen, off, int64(len(dest)))
	var total int64
	kind := h.srv.class.kind(ctx)
	// The scanner, analysis jobs and every reader nobody listed read the middle from the remote.
	background := kind == readerBackground || kind == readerOther
	if kind == readerStream {
		h.wantNow() // someone pressed play: ask for the middle now, not at the end of the head
	}
	for _, sg := range segs {
		p := dest[sg.Off-off : sg.Off-off+sg.N]
		if sg.Kind == Mid && !background && !m.Pending {
			if err := h.readPlayerMid(ctx, p, sg.Off); err != nil {
				if ctx.Err() != nil {
					return nil, syscall.EINTR
				}
				log.Printf("read %s: offset %d: %v", m.ID, sg.Off, err)
				return nil, syscall.EIO
			}
			h.local.Add(sg.N)
			h.srv.m.BytesLocal.Add(sg.N)
		} else if sg.Kind == Mid {
			if err := h.readMid(ctx, p, sg.Off); err != nil {
				if ctx.Err() != nil {
					return nil, syscall.EINTR
				}
				var bc *badChunkError
				if errors.As(err, &bc) {
					h.srv.m.BadChunks.Add(1)
					h.srv.ev.EmitBad(m.ID, bc.Offset)
				}
				if errors.Is(err, errSlotTimeout) {
					h.srv.ev.EmitSlotTimeout(m.ID)
				}
				log.Printf("read %s: offset %d: %v", m.ID, sg.Off, err)
				return nil, syscall.EIO
			}
			h.remote.Add(sg.N)
			h.srv.m.BytesRemote.Add(sg.N)
			if h.remoteSeen.CompareAndSwap(false, true) {
				h.srv.ev.Emit(m.ID, "remote_read", h.local.Load(), h.remote.Load())
			}
		} else {
			if _, err := h.stubFile().ReadAt(p, sg.Off); err != nil {
				log.Printf("read %s: stub offset %d: %v", m.ID, sg.Off, err)
				return nil, syscall.EIO
			}
			h.local.Add(sg.N)
			h.srv.m.BytesLocal.Add(sg.N)
			if sg.Kind == Head {
				if background {
					h.maybeWarm(sg.Off + sg.N)
				} else {
					h.maybeWant(sg.Off + sg.N)
				}
			}
		}
		total += sg.N
	}
	return fuse.ReadResultData(dest[:total]), 0
}

func (h *handle) newStream(off int64) *stream {
	return h.startStream(off, false)
}

func (h *handle) startStream(off int64, warm bool) *stream {
	s := h.srv.remote.startStream(h.m.ID, h.m.RemotePath, h.ck.alignDown(off), h.m.MidEnd(), h.ck, warm)
	h.st = s
	h.cur.Store(s)
	return s
}

// dropStream cancels the current stream. h.mu must be held.
func (h *handle) dropStream() {
	if h.st != nil {
		h.st.Close()
		h.st = nil
		h.cur.Store(nil)
	}
}

// demoteStream keeps the current stream as the secondary one (closing the
// previous secondary) so a read at a distant second position can come back to
// it. h.mu must be held.
func (h *handle) demoteStream() {
	if h.st2 != nil {
		h.st2.Close()
	}
	h.st2 = h.st
	h.cur2.Store(h.st)
	h.st = nil
	h.cur.Store(nil)
	h.armSecondary()
}

// armSecondary (re)starts the expiry of the secondary stream. h.mu must be held.
func (h *handle) armSecondary() {
	if h.st2Timer != nil {
		h.st2Timer.Stop()
		h.st2Timer = nil
	}
	s := h.st2
	if s == nil {
		return
	}
	h.st2Timer = time.AfterFunc(secondaryKeep, func() {
		h.mu.Lock()
		defer h.mu.Unlock()
		if h.st2 == s {
			s.Close()
			h.st2 = nil
			h.cur2.Store(nil)
		}
	})
}

// pickStream makes the stream that covers off the current one, if either does.
// h.mu must be held.
func (h *handle) pickStream(off int64) bool {
	if h.st != nil && h.st.covers(off) {
		return true
	}
	if h.st2 != nil && h.st2.covers(off) {
		h.st, h.st2 = h.st2, h.st
		h.cur.Store(h.st)
		h.cur2.Store(h.st2)
		h.armSecondary()
		return true
	}
	return false
}

// maybeWarm starts the remote stream at head_len once a head read gets within
// the last quarter of the head, so the middle is already flowing when the
// reader gets there.
func (h *handle) maybeWarm(readEnd int64) {
	if readEnd < h.m.HeadLen*3/4 || !h.mu.TryLock() {
		return
	}
	defer h.mu.Unlock()
	if h.closed.Load() {
		return
	}
	// Start (or restart, if the stream failed or a seek moved it away) a
	// stream at the head of the middle. A live stream that already covers it
	// is left alone.
	// An evicted stream that still holds the start of the middle is kept:
	// restarting it would refetch the read-ahead for nothing.
	if h.pickStream(h.m.HeadLen) {
		return
	}
	h.demoteStream()
	h.startStream(h.m.HeadLen, true)
}

func (h *handle) readMid(ctx context.Context, p []byte, off int64) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.closed.Load() {
		return errHandleClosed
	}
	if h.lastErr != nil && time.Since(h.lastErrAt) < failCooldown && h.ck.alignDown(off) == h.lastErrAt0 {
		return h.lastErr // only the region that just failed fails fast
	}
	for attempt := 0; attempt < 4; attempt++ {
		if !h.pickStream(off) {
			h.demoteStream() // keep the old one for a second read position
			h.newStream(off)
		}
		err := h.st.readAt(ctx, p, off)
		if err == nil {
			h.lastErr = nil
			return nil
		}
		h.dropStream()
		if errors.Is(err, errStreamClosed) || errors.Is(err, errOutOfWindow) {
			if h.closed.Load() {
				return errHandleClosed
			}
			continue // idle timeout or race with a trim: start a fresh stream
		}
		var bc *badChunkError
		if errors.As(err, &bc) && (bc.Offset < h.ck.alignDown(off) || bc.Offset >= off+int64(len(p))) {
			// The stream ran ahead into a bad chunk this read does not need.
			continue
		}
		if ctx.Err() == nil && !errors.As(err, &bc) { // a bad chunk says nothing about other chunks
			h.lastErr, h.lastErrAt, h.lastErrAt0 = err, time.Now(), h.ck.alignDown(off)
		}
		return err
	}
	return errStreamClosed
}

// Release implements fs.FileReleaser.
func (h *handle) Release(ctx context.Context) syscall.Errno {
	if !h.closed.CompareAndSwap(false, true) {
		return 0
	}
	if s := h.cur.Load(); s != nil {
		s.Close()
	}
	if s := h.cur2.Load(); s != nil {
		s.Close()
	}
	h.mu.Lock()
	h.dropStream()
	if h.st2 != nil {
		h.st2.Close()
		h.st2 = nil
	}
	if h.st2Timer != nil {
		h.st2Timer.Stop()
	}
	h.mu.Unlock()
	h.stubMu.Lock()
	h.stub.Close()
	for _, f := range h.oldStubs {
		f.Close()
	}
	h.oldStubs = nil
	h.stubMu.Unlock()
	h.srv.m.OpenHandles.Add(-1)
	h.srv.ev.Emit(h.m.ID, "close", h.local.Load(), h.remote.Load())
	return 0
}
