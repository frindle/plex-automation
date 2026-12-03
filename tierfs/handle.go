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
// a read that comes back to it. It is frozen meanwhile (it fetches nothing
// more than the piece in flight), so a real seek leaves a stale request that
// holds its slot for this long but pulls no further read-ahead; then it is
// cancelled.
var secondaryKeep = time.Second

var errHandleClosed = errors.New("handle closed")

// handle is one open file. It owns the stub descriptor and up to two remote
// streams: the current one and the previous one, kept briefly (see
// demoteStream).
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

	stalledAt atomic.Int64 // unix ns of the last time a wait for the promote gave up with no progress

	okMu     sync.Mutex
	okChunks map[*os.File]map[int64]struct{} // chunks already seen hole-free on that exact fd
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

// headTailStub is the stub fd for a head or tail read: it follows a rebuilt
// inode too, so a handle that only reads its ends (a scanner, a paused player)
// does not keep serving the damaged ends the rebuild replaced.
func (h *handle) headTailStub() *os.File {
	if f, err := h.freshStub(); err == nil {
		return f
	}
	return h.stubFile()
}

// freshStub returns the stub fd, first reopening the path if it is no longer
// the inode the fd was opened on. The promote can rebuild a damaged stub
// (rename of a new sparse file over the path); the chunks it then lists in the
// fill file are in the new inode, and the old fd would serve its holes as
// zeros. If the path cannot be examined the current fd is kept. A swap also
// resets the view of the fill file: whatever it has seen listed was written
// into the old inode (or is stale), and the new file's own fill file starts
// again.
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
	h.fill.reset()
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
	background := kind == readerBackground || kind == readerOther || kind == readerAlign
	// Their remote bytes are charged to the daily budget, except the live switch's.
	budgeted := background && kind != readerAlign
	if kind == readerStream {
		h.wantNow() // someone pressed play: ask for the middle now, not at the end of the head
	}
	for _, sg := range segs {
		p := dest[sg.Off-off : sg.Off-off+sg.N]
		if sg.Kind == Mid && !background && !m.Pending {
			viaRemote, err := h.readPlayerMid(ctx, p, sg.Off)
			if err != nil {
				if ctx.Err() != nil {
					return nil, syscall.EINTR
				}
				log.Printf("read %s: offset %d: %v", m.ID, sg.Off, err)
				return nil, syscall.EIO
			}
			if viaRemote {
				h.countRemote(sg.N)
			} else {
				h.local.Add(sg.N)
				h.srv.m.BytesLocal.Add(sg.N)
			}
		} else if sg.Kind == Mid {
			if err := h.readMid(ctx, p, sg.Off, budgeted); err != nil {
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
				if errors.Is(err, errBgBudget) {
					h.srv.m.BgRefused.Add(1)
				}
				log.Printf("read %s: offset %d: %v", m.ID, sg.Off, err)
				return nil, syscall.EIO
			}
			h.countRemote(sg.N)
			if kind == readerOther {
				h.srv.m.BytesOther.Add(sg.N)
			} else if background {
				h.srv.m.BytesBg.Add(sg.N)
			}
		} else {
			if _, err := h.headTailStub().ReadAt(p, sg.Off); err != nil {
				log.Printf("read %s: stub offset %d: %v", m.ID, sg.Off, err)
				return nil, syscall.EIO
			}
			h.local.Add(sg.N)
			h.srv.m.BytesLocal.Add(sg.N)
			if sg.Kind == Head {
				switch {
				case !background:
					h.maybeWant(sg.Off + sg.N)
				case !budgeted || h.srv.bgBudget.Allow():
					h.maybeWarm(sg.Off+sg.N, budgeted)
				}
				// A background or unlisted reader never writes a want: with the budget spent it
				// does nothing, so it cannot start a whole-file promote from the provider.
			}
		}
		total += sg.N
	}
	return fuse.ReadResultData(dest[:total]), 0
}

// countRemote counts n bytes served from the remote, and the first time on this
// handle says so in the event log.
func (h *handle) countRemote(n int64) {
	h.remote.Add(n)
	h.srv.m.BytesRemote.Add(n)
	if h.remoteSeen.CompareAndSwap(false, true) {
		h.srv.ev.Emit(h.m.ID, "remote_read", h.local.Load(), h.remote.Load())
	}
}

func (h *handle) newStream(off int64, budgeted bool) *stream {
	return h.startStream(off, false, budgeted)
}

// startStream starts a remote stream. A budgeted one (opened for a background or
// unlisted reader) is charged with every byte it receives, the read-ahead included.
func (h *handle) startStream(off int64, warm, budgeted bool) *stream {
	var bud *byteBudget
	if budgeted {
		bud = h.srv.bgBudget
	}
	s := h.srv.remote.startStream(h.m.ID, h.m.RemotePath, h.ck.alignDown(off), h.m.MidEnd(), h.ck, warm, bud)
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
	if h.st == nil {
		return // nothing to demote: keep the secondary for the read that comes back to it
	}
	if h.st2 != nil {
		h.st2.Close()
	}
	h.st.freeze()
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
		h.st.unfreeze()
		if h.st2 != nil {
			h.st2.freeze()
		}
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
func (h *handle) maybeWarm(readEnd int64, budgeted bool) {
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
	h.startStream(h.m.HeadLen, true, budgeted)
}

// readMid reads the middle from the remote. A budgeted read is refused at once, with no
// remote request, when the daily byte budget is spent.
func (h *handle) readMid(ctx context.Context, p []byte, off int64, budgeted bool) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.closed.Load() {
		return errHandleClosed
	}
	if budgeted && !h.srv.bgBudget.Allow() {
		return errBgBudget
	}
	if h.lastErr != nil && time.Since(h.lastErrAt) < failCooldown && h.ck.alignDown(off) == h.lastErrAt0 {
		return h.lastErr // only the region that just failed fails fast
	}
	for attempt := 0; attempt < 4; attempt++ {
		if !h.pickStream(off) {
			h.demoteStream() // keep the old one for a second read position
			h.newStream(off, budgeted)
		}
		err := h.st.readAt(ctx, p, off)
		if err == nil {
			h.lastErr = nil
			return nil
		}
		if ctx.Err() != nil && errors.Is(err, ctx.Err()) {
			// This read was interrupted or cancelled; the stream and its read-ahead are fine.
			return err
		}
		h.dropStream()
		if errors.Is(err, errBgBudget) {
			if budgeted {
				return err
			}
			continue // a background reader's stream ran dry; this reader is not charged: start its own
		}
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
