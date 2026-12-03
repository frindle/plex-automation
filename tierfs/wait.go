package tierfs

import (
	"context"
	"errors"
	"os"
	"path/filepath"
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
	// errFillStalled: the promote has listed nothing new for TIERFS_FILL_STALL_S (no runner, or a
	// crash loop). The read goes to the remote instead of waiting out TIERFS_WAIT_S.
	errFillStalled = errors.New("the promote is not making progress")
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

// holeIn reports whether any byte of [off, off+n) in the stub is a hole, that
// is, a part the promote has not written. Anything it cannot tell counts as a
// hole: a player must never get zeros that are not the file's data.
func (h *handle) holeIn(off, n int64) bool {
	h.seekMu.Lock()
	defer h.seekMu.Unlock()
	stub, err := h.freshStub()
	if err != nil {
		return true
	}
	return holeInFile(stub, off, n)
}

// holeInFile is holeIn on one given fd. h.seekMu must be held.
func holeInFile(stub *os.File, off, n int64) bool {
	fd := int(stub.Fd())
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

func (h *handle) fillFileExists() bool {
	_, err := os.Stat(filepath.Join(h.srv.cfg.Manifests, h.m.ID+".fill"))
	return err == nil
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
// the head, ask for the start of the middle.
func (h *handle) maybeWant(readEnd int64) {
	if readEnd < h.m.HeadLen*3/4 {
		return
	}
	h.wantNow()
}

// wantNow asks for the start of the middle, once per handle. A Plex stream
// calls it on its first read of any part of the file.
func (h *handle) wantNow() {
	if !h.warmed.CompareAndSwap(false, true) {
		return
	}
	h.noteWant(h.m.HeadLen)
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

// readPlayerMid serves a middle read from the stub, once the promote has
// listed every chunk it touches. The promote can rebuild the stub while the
// handle is open; the fd is looked at again after every wait, and a read only
// goes ahead on the very fd the wait was for, so a swap in between waits again
// (the fill view is reset by the swap) instead of reading zeros from a new hole.
// It reports true when the bytes came from the remote: the promote finished and took the stub's
// name away, or it makes no progress (U7), so the verified remote has them.
func (h *handle) readPlayerMid(ctx context.Context, p []byte, off int64) (bool, error) {
	n := int64(len(p))
	first, last := h.ck.alignDown(off), h.ck.alignDown(off+n-1)
	began := time.Now()
	for try := 0; try < 4; {
		if h.closed.Load() {
			return false, errHandleClosed
		}
		stub, err := h.freshStub() // the promote may have rebuilt the stub since open
		if err != nil {
			return false, err
		}
		if !h.allDone.Load() || h.holeIn(off, n) {
			if err := h.waitChunks(ctx, first, last, off, n); err != nil {
				if (errors.Is(err, errNoData) && h.stubPathGone()) || errors.Is(err, errFillStalled) {
					// Either the promote finished and took the stub's name away (this fd is the
					// old inode and still has holes), or nothing is filling it any more: the
					// verified remote has the bytes.
					return true, h.readMid(ctx, p, off, false)
				}
				return false, err
			}
		}
		if cur, err := h.freshStub(); err != nil {
			return false, err
		} else if cur != stub {
			try++
			continue // rebuilt while waiting: the listed chunks are in the new inode
		}
		if !h.allDone.Load() && h.exactHole(stub, first, last) {
			// Whatever the fill view says, never read a hole from the exact fd in hand.
			if h.stubPathGone() {
				return true, h.readMid(ctx, p, off, false)
			}
			// The fill file lists chunks the inode in hand does not have yet (the promote renamed
			// a rebuilt stub into place and has not removed the old fill file). That is a wait,
			// not a failure: ask the fill file again after a poll.
			h.fill.reset()
			if time.Since(began) >= h.srv.cfg.WaitTimeout {
				h.srv.m.WaitTimeouts.Add(1)
				return false, errWaitTimeout
			}
			t := time.NewTimer(h.srv.cfg.FillPoll)
			select {
			case <-ctx.Done():
				t.Stop()
				return false, ctx.Err()
			case <-t.C:
			}
			continue
		}
		if _, err := stub.ReadAt(p, off); err != nil {
			return false, err
		}
		if cur := h.stubFile(); cur != stub {
			try++
			continue // swapped during the read: do not trust bytes from the old inode
		}
		return false, nil
	}
	return false, errNoData
}

// exactHole reports whether any chunk in [first, last] has a hole in this very fd. A chunk
// seen whole once stays whole (the promote only adds), so each chunk is looked at once per fd:
// no lseek per read while the stub is being written.
func (h *handle) exactHole(stub *os.File, first, last int64) bool {
	h.okMu.Lock()
	seen := h.okChunks[stub]
	all := seen != nil
	for c := first; all && c <= last; c += h.ck.size {
		_, ok := seen[c]
		all = ok
	}
	h.okMu.Unlock()
	if all {
		return false
	}
	end := min(last+h.ck.size, h.m.MidEnd())
	h.seekMu.Lock()
	hole := holeInFile(stub, first, end-first)
	h.seekMu.Unlock()
	if hole {
		return true
	}
	h.okMu.Lock()
	if h.okChunks == nil {
		h.okChunks = map[*os.File]map[int64]struct{}{}
	}
	if h.okChunks[stub] == nil {
		h.okChunks[stub] = map[int64]struct{}{}
	}
	for c := first; c <= last; c += h.ck.size {
		h.okChunks[stub][c] = struct{}{}
	}
	h.okMu.Unlock()
	return false
}

// stubPathGone reports whether the stub's name no longer exists (the promote
// linked the finished file into the library and removed it).
func (h *handle) stubPathGone() bool {
	_, err := os.Lstat(h.m.StubPath)
	return errors.Is(err, os.ErrNotExist)
}

func (h *handle) waitChunks(ctx context.Context, first, last, off, n int64) error {
	if _, miss := h.firstMissing(first, last); !miss {
		return nil
	}
	now := time.Now()
	h.fill.refresh(now)
	if _, miss := h.firstMissing(first, last); !miss {
		return nil
	}
	srv := h.srv
	if sa := h.stalledAt.Load(); sa != 0 && time.Since(time.Unix(0, sa)) < stallMemory && !h.fill.lastProgress().After(time.Unix(0, sa)) {
		// The promote was found stalled a moment ago and has listed nothing since: do not wait it
		// out again. The want still goes out, so a runner that comes back picks it up.
		if miss, ok := h.firstMissing(first, last); ok {
			h.sendWant(miss, true)
		}
		return errFillStalled
	}
	start, sent := now, now
	srv.m.WaitReads.Add(1)
	srv.m.WaitingReads.Add(1)
	defer srv.m.WaitingReads.Add(-1)
	for {
		miss, missing := h.firstMissing(first, last)
		switch {
		case !missing:
			return nil
		case h.fill.isFailed():
			srv.m.WaitFailed.Add(1)
			return errFillFailed
		case h.manifestGone():
			// The manifest is gone. That normally means the promote finished
			// and the stub is whole; if the range still has holes it is not.
			if !h.holeIn(off, n) {
				return nil
			}
			if !h.fillFileExists() {
				srv.m.WaitFailed.Add(1)
				return errNoData
			}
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
		if st := srv.cfg.FillStall; st > 0 && st < srv.cfg.WaitTimeout && time.Since(since) >= st {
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
