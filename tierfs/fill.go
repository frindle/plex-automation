package tierfs

import (
	"bytes"
	"errors"
	"os"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

// fillView follows one <id>.fill file. The promote appends one decimal chunk
// start per line after the chunk is on disk, and `failed <offset>` when it
// gives up. A `wait` line lists nothing: the runner is re-reading a chunk that
// came back wrong, or rebuilding the middle from another release (the live
// stitch), and the chunks come, so a player keeps waiting instead of reading a
// remote that has nothing. A `hold <offset>` line takes a chunk back from readers
// until an `open <offset>` line: the live stitch is rewriting bytes in it, so
// whatever the stub holds there may not be the file's final bytes. A held chunk
// counts as not listed, and a read of it waits however the runner behaves (it
// never goes to the remote). The view only ever reads the new bytes.
type fillView struct {
	path string

	mu       sync.Mutex
	pos      int64
	ino      uint64
	partial  []byte
	have     map[int64]struct{}
	held     map[int64]struct{}
	failed   bool
	lastGrow time.Time // when a refresh last found a new line
	lastRead time.Time // when refreshEvery last read
}

func newFillView(path string) *fillView {
	return &fillView{path: path, have: map[int64]struct{}{}, held: map[int64]struct{}{}}
}

// refresh reads whatever was appended since the last call.
// The lock is held from the open on: a reset that comes between the open and
// the read must not get the lines of a fill file opened before it.
func (v *fillView) refresh(now time.Time) {
	v.mu.Lock()
	defer v.mu.Unlock()
	f, err := os.Open(v.path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			// The promote removed the file (a new cycle, or it finished): what was listed
			// in it, and a failed line, no longer stand.
			v.pos, v.ino, v.partial, v.have, v.held, v.failed = 0, 0, nil, map[int64]struct{}{}, map[int64]struct{}{}, false // v.mu is held
		}
		return
	}
	defer f.Close()
	fi, err := f.Stat()
	if err != nil {
		return
	}
	var ino uint64
	if st, ok := fi.Sys().(*syscall.Stat_t); ok {
		ino = uint64(st.Ino)
	}
	if fi.Size() < v.pos || (v.ino != 0 && ino != v.ino) { // replaced: start again
		v.pos, v.partial, v.have, v.held, v.failed = 0, nil, map[int64]struct{}{}, map[int64]struct{}{}, false
	}
	v.ino = ino
	buf := make([]byte, 64<<10)
	for {
		n, _ := f.ReadAt(buf, v.pos)
		if n <= 0 {
			return
		}
		v.pos += int64(n)
		v.partial = append(v.partial, buf[:n]...)
		for {
			i := bytes.IndexByte(v.partial, '\n')
			if i < 0 {
				break
			}
			line := strings.TrimSpace(string(v.partial[:i]))
			v.partial = v.partial[i+1:]
			if v.addLine(line) {
				v.lastGrow = now
			}
		}
	}
}

// reset forgets every line read so far: they were listed for a stub the
// handle no longer reads. The next refresh reads the fill file from its start.
func (v *fillView) reset() {
	v.mu.Lock()
	defer v.mu.Unlock()
	v.pos, v.ino, v.partial, v.have, v.held, v.failed = 0, 0, nil, map[int64]struct{}{}, map[int64]struct{}{}, false
}

func (v *fillView) addLine(line string) bool {
	if line == "wait" {
		return true
	}
	if rest, ok := strings.CutPrefix(line, "failed"); ok {
		if _, err := strconv.ParseInt(strings.TrimSpace(rest), 10, 64); err == nil {
			v.failed = true
			return true
		}
		return false
	}
	for _, kw := range []string{"hold", "open"} {
		if rest, ok := strings.CutPrefix(line, kw+" "); ok {
			n, err := strconv.ParseInt(strings.TrimSpace(rest), 10, 64)
			if err != nil || n < 0 {
				return false
			}
			if kw == "hold" {
				v.held[n] = struct{}{}
			} else {
				delete(v.held, n)
			}
			return true
		}
	}
	n, err := strconv.ParseInt(line, 10, 64)
	if err != nil || n < 0 {
		return false
	}
	v.have[n] = struct{}{}
	return true
}

// has reports whether readers may take the chunk at off: it is listed and not held.
func (v *fillView) has(off int64) bool {
	v.mu.Lock()
	defer v.mu.Unlock()
	_, ok := v.have[off]
	_, held := v.held[off]
	return ok && !held
}

// isHeld reports whether the chunk at off is held back by the live stitch.
func (v *fillView) isHeld(off int64) bool {
	v.mu.Lock()
	defer v.mu.Unlock()
	_, held := v.held[off]
	return held
}

// refreshEvery reads the fill file unless it was read less than d ago.
func (v *fillView) refreshEvery(now time.Time, d time.Duration) {
	v.mu.Lock()
	recent := now.Sub(v.lastRead) < d
	if !recent {
		v.lastRead = now
	}
	v.mu.Unlock()
	if !recent {
		v.refresh(now)
	}
}

func (v *fillView) isFailed() bool {
	v.mu.Lock()
	defer v.mu.Unlock()
	return v.failed
}

func (v *fillView) lastProgress() time.Time {
	v.mu.Lock()
	defer v.mu.Unlock()
	return v.lastGrow
}
