package tierfs

import (
	"context"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"sync/atomic"
	"syscall"
	"time"
)

// wantSpan is how far past the last want a read may go before the handle
// writes another one.
const wantSpan = 64 << 20

// wantResend is how often a read that is still waiting writes its want again,
// span or not. The promote follows the latest want of any handle, so another
// viewer of the same file can take it elsewhere; without the resend this read
// would wait until the fill wrapped round to it.
var wantResend = 2 * time.Second

var (
	errFillFailed  = errors.New("promote failed")
	errWaitTimeout = errors.New("no progress from the promote")
	errNoData      = errors.New("range is not on disk and nothing is filling it")
	// errFillStalled: the promote has listed nothing new for TIERFS_FILL_STALL_S, never started in
	// TIERFS_NOFILL_S, or the runner is paused (no runner, or a crash loop). The read goes to the remote instead of waiting out TIERFS_WAIT_S.
	errFillStalled = errors.New("the promote is not making progress")
	errStubMoved   = errors.New("the stub was replaced")
	// errRetryRemote: a chunk the remote failed to verify has waited a stall window for a running
	// promote; the remote is asked once more, and the wait goes on if it fails again.
	errRetryRemote = errors.New("the remote is tried again")
)

// stallMemory is how long a stalled promote is remembered: reads in that time go to the
// remote at once instead of each waiting out the stall again, until the fill file moves.
const stallMemory = 10 * time.Minute

// Linux lseek whence values. They are fixed numbers there; the syscall package
// does not export them for every platform tierfs builds on.
const (
	seekData = 3
	seekHole = 4
)

// holeIn reports whether any byte of [off, off+n) in f, a stub this handle
// holds, is a hole, that is, a part the promote has not written. Anything it
// cannot tell counts as a hole: a player must never get zeros that are not the
// file's data.
func (h *handle) holeIn(f *os.File, off, n int64) bool {
	h.seekMu.Lock()
	defer h.seekMu.Unlock()
	h.holeChecks.Add(1)
	fd := int(f.Fd())
	end := off + n
	for pos := off; pos < end; {
		d, err := syscall.Seek(fd, pos, seekData)
		if err != nil || d > pos {
			return true // ENXIO: only hole to the end of the file
		}
		hs, err := syscall.Seek(fd, pos, seekHole)
		if err != nil {
			return true
		}
		pos = hs
	}
	return false
}

// runnerPaused reports whether the runner's pause file exists, looked at most once a second.
func (s *Server) runnerPaused() bool {
	if s.cfg.RunnerPauseFile == "" {
		return false
	}
	s.pauseMu.Lock()
	defer s.pauseMu.Unlock()
	if now := time.Now(); now.Sub(s.pauseChk) >= time.Second {
		_, err := os.Stat(s.cfg.RunnerPauseFile)
		s.pauseOn, s.pauseChk = err == nil, now
	}
	return s.pauseOn
}

func (h *handle) fillFileExists() bool {
	_, err := os.Stat(filepath.Join(h.srv.cfg.Manifests, h.m.ID+".fill"))
	return err == nil
}

// promoteAlive tells whether a promote of a never hashed row runs: it holds a lock on the manifest (ops._alive),
// which the kernel frees with the process. A killed one leaves only its fill file behind.
func (h *handle) promoteAlive() bool {
	f, err := os.Open(filepath.Join(h.srv.cfg.Manifests, h.m.ID+".json"))
	if err != nil {
		return false
	}
	defer f.Close() // frees a lock taken here
	return syscall.Flock(int(f.Fd()), syscall.LOCK_SH|syscall.LOCK_NB) == syscall.EWOULDBLOCK
}

// noteWant writes a want event for the chunk at off, unless it falls in the
// 64 MiB after this handle's last want.
func (h *handle) noteWant(off int64) { h.sendWant(off, false) }

// sendWant writes a want event for the chunk at off; with force it does so
// even inside the span.
func (h *handle) sendWant(off int64, force bool) {
	h.wantMu.Lock()
	send := force || !h.hasWant || off < h.lastW || off >= h.lastW+wantSpan
	if send {
		h.hasWant, h.lastW = true, off
	}
	h.wantMu.Unlock()
	if send {
		h.srv.m.WantEvents.Add(1)
		h.srv.ev.EmitWant(h.m.ID, off)
	}
}

// maybeWant is the player pre-warm: once a read reaches the last quarter of
// the head, ask for the start of the middle. A short head is 300 s: there the
// first quarter is enough, so a rebuild has 225 s left to show its first
// picture; a page that is only opened reads less than that.
func (h *handle) maybeWant(readEnd int64) {
	if h.m.Small {
		return // opening a page reads past it: the press of play, a Plex stream or the middle's reads ask
	}
	at := h.m.HeadLen * 3 / 4
	if h.m.Short {
		at = h.m.HeadLen / 4
	}
	if readEnd < at {
		return
	}
	h.wantNow()
}

// wantNow asks for the start of the middle, once per handle. A Plex stream
// calls it on its first read of any part of the file. It is a guess, so it is not
// kept as this handle's last want: the first read that misses then sends its own,
// also within wantSpan (12 minutes of a small file), and none follows a real one.
func (h *handle) wantNow() {
	if !h.warmed.CompareAndSwap(false, true) {
		return
	}
	h.wantMu.Lock()
	asked := h.hasWant
	h.wantMu.Unlock()
	if !asked {
		h.srv.m.WantEvents.Add(1)
		h.srv.ev.EmitWant(h.m.ID, h.m.HeadLen)
	}
}

// anyHeld reports whether a chunk in [first, last] is held back by the live stitch. A read of
// one never goes to the remote, whether the runner is paused, restarting or silent: the remote
// copy of the stretch is gone or is not the rebuilt bytes, and the rebuild comes back.
func (h *handle) anyHeld(first, last int64) bool {
	for c := first; c <= last; c += h.ck.size {
		if h.fill.isHeld(c) {
			return true
		}
	}
	return false
}

// firstMissing returns the start of the first chunk in [first, last] that the
// fill file does not list yet.
func (h *handle) firstMissing(first, last int64) (int64, bool) {
	for c := first; c <= last; c += h.ck.size {
		if !h.fill.has(c) {
			return c, true
		}
	}
	return 0, false
}

// manifestGone reports whether the promote has finished and removed the
// manifest. From then on the stub inode is the whole file.
func (h *handle) manifestGone() bool {
	if h.allDone.Load() {
		return true
	}
	if _, err := os.Stat(filepath.Join(h.srv.cfg.Manifests, h.m.ID+".json")); errors.Is(err, os.ErrNotExist) {
		h.allDone.Store(true)
		return true
	}
	return false
}

// manifestBack undoes allDone when the manifest is there again: the row was offloaded again
// while this handle stayed open. The stub is then the file the handle holds with its middle
// punched anew, and the listing kept from the finished promote names chunks that are holes
// now, so it is dropped and the handle reads like one opened after the offload. Asked only
// by a read that found a hole in a file taken for whole.
func (h *handle) manifestBack() {
	if !h.allDone.Load() {
		return
	}
	if _, err := os.Stat(filepath.Join(h.srv.cfg.Manifests, h.m.ID+".json")); err != nil {
		return
	}
	h.fill.reset()
	h.allDone.Store(false)
}

// readPlayerMid serves a middle read from the stub, once the promote has
// listed every chunk it touches. It reports true when the bytes came from the remote: nothing is
// filling the file any more (U7), or the stub this handle holds was replaced and then its name went
// too (the promote finished), so the verified remote has them.
//
// The fill listing is only good for the stub it was read for. A rebuild (the
// promote's repair of a damaged head or tail, or the restub command) removes
// the fill file and renames a new, sparse stub in, possibly under an open
// handle: the handle's listing then still names chunks the new file lacks,
// and a new fill file names chunks the old file lacks. So the listing decides
// only while the stub path still names the file the handle holds. Otherwise
// the file held decides: the promote writes only checked chunks, so a range it
// holds with no hole is the file's data; else the handle moves to the new
// stub, drops the listing and waits for the new one.
func (h *handle) readPlayerMid(ctx context.Context, p []byte, off int64) (bool, error) {
	n := int64(len(p))
	first, last := h.ck.alignDown(off), h.ck.alignDown(off+n-1)
	began := time.Now()
	for {
		if h.closed.Load() {
			return false, errHandleClosed
		}
		f := h.stubFile()
		// The manifest is looked for on every read, not only by a read that waits: the promote
		// removes it and then the fill file, and with no fill file every chunk looks unlisted,
		// so the rest of the film would be read from the remote although the file is whole.
		if !h.manifestGone() || h.holeIn(f, off, n) {
			h.manifestBack()
			if through, ok := h.cueThrough(first, off+n); ok && h.remoteNow(first, last, ctx.Value(pageOnlyKey{}) != nil) &&
				h.remoteFirst(ctx, p, off, first, last, through) {
				return true, nil
			}
			// A bad or unreachable chunk: wait on the promote, whose rebuild fills a lost stretch.
			if err := h.waitChunks(ctx, f, first, last, off, n); err != nil && !errors.Is(err, errStubMoved) {
				// errNoData: the manifest is gone, the range has a hole, nothing fills it and the file
				// held is not L. The remote is checked chunk by chunk, so it serves the bytes or fails.
				if errors.Is(err, errFillStalled) || errors.Is(err, errNoData) {
					err := h.readMid(h.sure(ctx), p, off, false)
					if bc := (*badChunkError)(nil); h.m.Pending && errors.As(err, &bc) {
						continue // the promote has it to settle: waited for like any chunk the remote lost (patient)
					}
					return true, err
				}
				if (errors.Is(err, errFillFailed) || errors.Is(err, errWaitTimeout)) && h.m.Pending {
					return true, h.readMid(ctx, p, off, false) // given up: the remote is the only copy, as with no promote
				}
				if errors.Is(err, errRetryRemote) {
					if h.readMid(h.sure(ctx), p, off, false) == nil {
						return true, nil
					}
					if lp := h.fill.lastProgress(); lp.After(began) {
						began = lp
					}
					if time.Since(began) >= h.srv.cfg.WaitTimeout {
						h.srv.m.WaitTimeouts.Add(1)
						if h.m.Pending {
							return true, h.readMid(ctx, p, off, false)
						}
						return false, errWaitTimeout
					}
					continue
				}
				return false, err
			}
		}
		// A stat and an fstat tell a replaced stub; SEEK_DATA runs only then, as on ZFS it
		// can wait for a txg sync while the fill keeps the stub dirty.
		at := h.stubAt(f)
		if at == stubSame {
			_, err := f.ReadAt(p, off)
			return false, err
		}
		if testHookStubReplaced != nil {
			testHookStubReplaced(h)
		}
		if !h.holeIn(f, off, n) {
			_, err := f.ReadAt(p, off)
			return false, err
		}
		if at == stubOrphaned {
			// The file this handle holds was replaced and nothing names it now: the promote
			// finished. The held inode still has holes, so the verified remote has the bytes.
			return true, h.readMid(ctx, p, off, false)
		}
		if at == stubReplaced && h.switchStub(f) {
			continue
		}
		if h.stubFile() != f {
			continue // a concurrent read (kernel readahead) switched first: wait on its file
		}
		h.srv.m.WaitFailed.Add(1)
		return false, errNoData
	}
}

// remoteFirst reads p from the remote, verified up to through. False: it failed, or the promote, which reads the
// same place over more connections, has listed chunks [first, last] sooner. The stub serves them then, and the
// stream is closed: its connection is the promote's, and a later read starts one at its own place.
func (h *handle) remoteFirst(ctx context.Context, p []byte, off, first, last, through int64) bool {
	rctx, stop := context.WithCancel(context.WithValue(ctx, remoteFirstKey{}, through))
	defer stop()
	// No burst right behind a chunk the promote listed first: while it stays just ahead of the viewer, every chunk
	// would start one and drop it again.
	if d := first - h.promoteWon.Load(); d < 0 || d > h.ck.size {
		rctx = context.WithValue(rctx, burstKey{}, true)
	}
	go func() {
		t := time.NewTicker(h.srv.cfg.FillPoll)
		defer t.Stop()
		for {
			select {
			case <-rctx.Done():
				return
			case now := <-t.C:
				h.fill.refreshEvery(now, holdLook)
				if _, missing := h.firstMissing(first, last); !missing {
					stop()
					return
				}
			}
		}
	}()
	err := h.readMid(rctx, p, off, false)
	if err != nil && rctx.Err() != nil && ctx.Err() == nil {
		h.mu.Lock()
		if h.st != nil && h.st.covers(off) { // else it is another read's
			h.dropStream()
		}
		h.mu.Unlock()
		h.promoteWon.Store(last)
	}
	return err == nil
}

// logSlow says where a viewer's remote-first read spent its time, if that was longWait or more or it is the first one
// of a new stream or a burst: one line per jump.
func (h *handle) logSlow(s *stream, began time.Time, off, through int64, err error) {
	conns := s.conns.Swap(0)
	if conns == 0 && time.Since(began) < longWait {
		return
	}
	after := func(at *atomic.Int64) string {
		if at.Load() == 0 {
			return "never"
		}
		return fmt.Sprintf("%.1fs", max(0, time.Unix(0, at.Load()).Sub(began).Seconds()))
	}
	how := "served by the remote"
	if errors.Is(err, context.Canceled) {
		how = "the promote was first, or the reader left"
	} else if err != nil {
		how = "the remote failed"
	}
	from := h.ck.alignDown(off)
	s.mu.Lock()
	got := max(0, min(s.end, through)-from)
	s.mu.Unlock()
	log.Printf("read %s: offset %d took %.1fs, %s: slot %s, first byte %s, last byte %s, %d of %d MiB to the next jump point, %d requests over %d connections brought %d MiB, %d streams in use, cue_next %t",
		h.m.ID, off, time.Since(began).Seconds(), how, after(&s.slotAt), after(&s.firstAt), after(&s.lastAt), got>>20,
		(through-from)>>20, s.reqs.Load(), max(1, conns), s.recv.Load()>>20, h.srv.m.ActiveStreams.Load(), h.hasCueNext())
}

func (h *handle) hasCueNext() bool { return int64(len(h.m.CueNext)) == h.m.NumChunks() }

// sure is the context of a remote read beside a promote. A pending manifest has no sums, so the zeros of a
// lost segment look like the file's: such a chunk is left to the promote, which reads its articles. With no
// promote, or a paused one, they are served, as the remote is the only copy.
func (h *handle) sure(ctx context.Context) context.Context {
	if !h.m.Pending || !h.fillFileExists() || !h.promoteAlive() || h.srv.runnerPaused() {
		return ctx
	}
	return context.WithValue(ctx, noZerosKey{}, true)
}

// testHookStubReplaced runs between finding the stub replaced and acting on it (tests only):
// where a concurrent read may switch the handle first.
var testHookStubReplaced func(*handle)

// Where the stub stands relative to a file the handle holds.
const (
	stubSame     = iota // the path names it, or the path is gone and it is still linked (now L)
	stubReplaced        // the path names another file: a rebuilt stub
	stubOrphaned        // the path is gone and so is every link to it
)

// stubAt tells where the stub stands relative to f. A missing path is not a replacement: the
// promote's last step unlinks the stub once L is the same inode, which this handle then keeps
// reading. Only a file nothing links any more (replaced, then the new stub went too) is not.
func (h *handle) stubAt(f *os.File) int {
	cur, err := f.Stat()
	if err != nil {
		return stubSame // the read on it reports the error
	}
	fi, err := os.Lstat(h.m.StubPath)
	if err != nil {
		if st, ok := cur.Sys().(*syscall.Stat_t); ok && st.Nlink == 0 {
			return stubOrphaned
		}
		return stubSame
	}
	if os.SameFile(fi, cur) {
		return stubSame
	}
	return stubReplaced
}

// isL reports whether f is L now: the promote's last step unlinks the stub path once L is the
// same inode, so the path is gone while f is still linked.
func (h *handle) isL(f *os.File) bool {
	if _, err := os.Lstat(h.m.StubPath); !errors.Is(err, os.ErrNotExist) {
		return false
	}
	cur, err := f.Stat()
	if err != nil {
		return false
	}
	st, ok := cur.Sys().(*syscall.Stat_t)
	return ok && st.Nlink > 0
}

func (h *handle) stubFile() *os.File {
	h.stubMu.RLock()
	defer h.stubMu.RUnlock()
	return h.stub
}

// switchStub moves the handle from `from` to the file the stub path names now, and drops the
// fill listing, which was read for `from`; the next refresh reads the fill file from its start.
// Both happen under stubMu, so no read takes the new file with the old file's listing. False
// when the handle no longer holds `from` (another read switched first) or the path names no
// usable file. The old file stays open until Release: a read may still hold it.
func (h *handle) switchStub(from *os.File) bool {
	f, err := os.OpenFile(h.m.StubPath, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return false
	}
	fi, err1 := f.Stat()
	old, err2 := from.Stat()
	if err1 != nil || err2 != nil || !fi.Mode().IsRegular() || fi.Size() != h.m.Size || os.SameFile(fi, old) {
		f.Close()
		return false
	}
	h.stubMu.Lock()
	defer h.stubMu.Unlock()
	if h.closed.Load() || h.stub != from {
		f.Close()
		return false
	}
	h.oldStubs = append(h.oldStubs, h.stub)
	h.stub = f
	h.fill.reset()
	return true
}

// remoteNow: a chunk of [first, last] is not listed yet and none is held for a rebuild, so the
// verified remote serves the read now rather than the player waiting for the promote. The want
// still goes out, so the promote fills the stub for the reads after this one.
// With quiet the read asks for nothing.
func (h *handle) remoteNow(first, last int64, quiet bool) bool {
	if h.srv.cfg.PlayerWaits || h.allDone.Load() {
		return false
	}
	now := time.Now()
	h.fill.refreshEvery(now, holdLook)
	if _, missing := h.firstMissing(first, last); missing {
		h.fill.refresh(now) // a hold line or the chunk may have come since: never go remote on a stale view
	}
	miss, missing := h.firstMissing(first, last)
	if !missing || h.anyHeld(first, last) {
		return false
	}
	if !quiet {
		h.noteWant(miss)
	}
	h.srv.m.RemoteFirst.Add(1)
	return true
}

// pageMax is how far into a file the Plex server may read because someone only opened the item's page (its
// probe stops at 20 MB).
const pageMax = 32 << 20

type pageOnlyKey struct{}

// pageOnly marks a read that may be no more than an opened page: the Plex server's, in the first pageMax bytes of a
// file with a small head. It is served from the remote without a want, or browsing would fetch whole files. A play
// is told by the runner (Plex's log), and by the server's first read past pageMax.
func (h *handle) pageOnly(ctx context.Context, kind readerKind, end int64) context.Context {
	if h.m.Small && kind == readerServer && end <= pageMax {
		return context.WithValue(ctx, pageOnlyKey{}, true)
	}
	return ctx
}

// cueAheadMax is the furthest a remote-first read looks ahead, held in memory by its stream. A file
// whose video cues are further apart is not read remote-first: its reads wait for the promote, whose
// fill holds a chunk back the same way on disk. A manifest without cue_gap (written before it was
// measured) gets this much: wider than the cue gap of nearly every file (10 s of 50 Mbit/s is 60 MiB).
const cueAheadMax = 64 << 20

// cueThrough is where the remote must be verified up to before a remote-first read of the chunks from
// first to end is
// served: through the chunk holding the first video cue after the read's last chunk, as
// livestitch.listable holds back the fill. A stretch lost past that chunk starts its rebuild at that
// cue or later, so it rewrites none of the bytes served; one lost before it fails the read, which
// then waits for the promote, whose stitch takes the chunks first. False: the cues are too far
// apart, or the remote already failed to verify a chunk this read would need.
func (h *handle) cueThrough(first, end int64) (int64, bool) {
	last := h.ck.alignDown(end - 1)
	through := end
	if h.hasCueNext() { // else it was made for another head or tail
		ahead := int64(h.m.CueNext[(last-h.m.HeadLen)/h.ck.size]) * h.ck.size
		if ahead > cueAheadMax {
			return 0, false
		}
		through = min(last+h.ck.size+ahead, h.m.MidEnd())
	} else {
		gap := int64(cueAheadMax)
		if h.m.CueGap != nil {
			gap = *h.m.CueGap
		}
		if gap > cueAheadMax {
			return 0, false
		}
		if gap > 0 {
			through = min(h.ck.alignDown(last+h.ck.size+gap)+h.ck.size, h.m.MidEnd())
		}
	}
	if b := h.badRemote.Load(); b >= first && b < through {
		return 0, false
	}
	return through, true
}

// holdLook is how stale the fill listing may be when a read of a listed chunk is let through.
const holdLook = 20 * time.Millisecond

// longWait: a player read that waits this long for the promote is logged (a stall the viewer may see).
var longWait = time.Second // tests shorten it

// waitChunks waits until the fill listing has every chunk in [first, last], for reads of f.
// errStubMoved: the stub path names another file than f, so the listing is no guide to f.
func (h *handle) waitChunks(ctx context.Context, f *os.File, first, last, off, n int64) error {
	// A hold line may have come since the listing was read: look again before a listed chunk is served
	// (not when the promote is over and the stub is whole).
	if !h.allDone.Load() {
		h.fill.refreshEvery(time.Now(), holdLook)
	}
	if _, miss := h.firstMissing(first, last); !miss {
		return nil
	}
	now := time.Now()
	h.fill.refresh(now)
	if _, miss := h.firstMissing(first, last); !miss {
		return nil
	}
	srv := h.srv
	// A chunk the remote failed to verify (lost, wrong or corrupt articles) is as gone as a held
	// one while a promote is running: only its rebuild can serve it, so the wait is not cut short
	// to the remote by the stall limit. With no promote (no fill file, nothing held) the no-fill
	// limit applies as usual: the read goes to the remote again, once per wait, and a clean
	// verify clears the mark.
	b := h.badRemote.Load()
	patient := b >= first && b <= last && (h.fillFileExists() || h.anyHeld(first, last))
	if srv.runnerPaused() && !h.anyHeld(first, last) {
		// No promote will start: skip the wait. The want still goes out for a runner that resumes.
		if miss, ok := h.firstMissing(first, last); ok {
			h.sendWant(miss, true)
		}
		srv.m.PausedRemote.Add(1)
		return errFillStalled
	}
	if sa := h.stalledAt.Load(); sa != 0 && !patient && time.Since(time.Unix(0, sa)) < stallMemory && !h.fill.lastProgress().After(time.Unix(0, sa)) && !h.anyHeld(first, last) {
		// The promote was found stalled a moment ago and has listed nothing since: do not wait it
		// out again. The want still goes out, so a runner that comes back picks it up.
		if miss, ok := h.firstMissing(first, last); ok {
			h.sendWant(miss, true)
		}
		return errFillStalled
	}
	start, sent := now, now
	srv.m.WaitReads.Add(1)
	defer func() {
		d := time.Since(start)
		srv.m.ObserveWait(d)
		if d >= longWait {
			log.Printf("read %s: offset %d waited %.1fs for the promote, cue_next %t", h.m.ID, off, d.Seconds(), h.hasCueNext())
		}
	}()
	srv.m.WaitingReads.Add(1)
	defer srv.m.WaitingReads.Add(-1)
	for {
		miss, missing := h.firstMissing(first, last)
		switch {
		case !missing:
			return nil
		case h.stubAt(f) == stubReplaced:
			// a rebuild renamed a new stub in: its fill file may be one the view cannot tell
			// from the old one (a reused inode number, the same length), so it is followed here
			return errStubMoved
		case h.fill.isFailed():
			srv.m.WaitFailed.Add(1)
			return errFillFailed
		case h.manifestGone():
			// The manifest is gone. That normally means the promote finished
			// and the stub is whole; if the range still has holes it is not,
			// unless the file held is L: then a hole is a run of zeros the
			// filesystem keeps as a hole (ZFS with compression does).
			if !h.holeIn(f, off, n) || h.isL(f) {
				return nil
			}
			if !h.fillFileExists() {
				srv.m.WaitFailed.Add(1)
				return errNoData
			}
		case h.m.Pending && h.fillFileExists() && !h.promoteAlive():
			h.noteWant(miss) // killed, its fill file left behind: the remote serves until the want brings a new one
			return errFillStalled
		}
		h.noteWant(miss)
		if time.Since(sent) >= wantResend {
			h.sendWant(miss, true)
			sent = time.Now()
		}
		since := start
		if lp := h.fill.lastProgress(); lp.After(since) {
			since = lp
		}
		// a promote whose fill file appears after this wait began (after its head/tail check) makes the wait patient too
		patient = b >= first && b <= last && (h.fillFileExists() || h.anyHeld(first, last))
		held := h.anyHeld(first, last) || patient
		if nf := srv.cfg.NoFill; !held && nf > 0 && nf < srv.cfg.WaitTimeout && time.Since(start) >= nf && !h.fillFileExists() {
			// No promote has started (the runner is down). Like a stall, and remembered the same
			// way until the fill file lists chunks.
			srv.m.FillStalls.Add(1)
			h.stalledAt.Store(time.Now().UnixNano())
			return errFillStalled
		}
		if st := srv.cfg.FillStall; patient && !h.anyHeld(first, last) && st > 0 && st < srv.cfg.WaitTimeout && time.Since(since) >= st {
			return errRetryRemote
		}
		if st := srv.cfg.FillStall; !held && st > 0 && st < srv.cfg.WaitTimeout && time.Since(since) >= st {
			srv.m.FillStalls.Add(1)
			h.stalledAt.Store(time.Now().UnixNano())
			return errFillStalled
		}
		if time.Since(since) >= srv.cfg.WaitTimeout {
			srv.m.WaitTimeouts.Add(1)
			return errWaitTimeout
		}
		t := time.NewTimer(srv.cfg.FillPoll)
		select {
		case <-ctx.Done():
			t.Stop()
			return ctx.Err()
		case <-t.C:
		}
		if h.closed.Load() {
			return errHandleClosed
		}
		h.fill.refresh(time.Now())
	}
}
