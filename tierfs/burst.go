package tierfs

import (
	"io"
	"sync"
	"sync/atomic"
	"time"
)

// A viewer who jumps waits until the remote is verified up to the next jump point, 8 to 12 MiB. One connection brings
// 2 to 4 MB/s, whatever the line could do (live test: 8 MiB in 4.0 s, 12 MiB in 5.7 s), so several fetch it.
const (
	burstPart  = 2 << 20  // one request
	burstConns = 8        // requests at once
	burstAhead = 16 << 20 // at least this much in one go: the player reads on at once, up to the jump point after that
)

// part is a chunk that a burst fetches.
type part struct {
	buf  *[]byte
	reqs sync.WaitGroup
	bad  atomic.Bool // a request failed: run reads the chunk itself, with its retries
}

// burst fetches the chunks from `from` up to `to` or further in the background, in file order, and returns them by
// offset with the end of the last one. It takes at most half of the slots that are free now: the next viewer needs
// one for his stream. With none or one the stream goes on alone, as its own slot idles during a burst, and the next
// chunk tries again.
func (s *stream) burst(from, to int64) (map[int64]*part, int64) {
	conns := 0
	for ; conns < burstConns && cap(s.r.sem)-len(s.r.sem) > conns; conns++ {
		select {
		case s.r.sem <- struct{}{}:
			continue
		default:
		}
		break
	}
	if conns < 2 {
		if conns == 1 {
			<-s.r.sem
		}
		return nil, from
	}
	s.conns.Store(int64(conns))
	type piece struct {
		p   *part
		off int64
		b   []byte
	}
	var pieces []piece
	parts := map[int64]*part{}
	to = min(s.limit, max(to, from+burstAhead))
	for from < to {
		n := min(s.ck.size, s.limit-from)
		p := &part{buf: getBuf(int(n))}
		parts[from] = p
		for at := int64(0); at < n; at += burstPart {
			p.reqs.Add(1)
			pieces = append(pieces, piece{p, from + at, (*p.buf)[at:min(at+burstPart, n)]})
		}
		from += n
	}
	todo := make(chan piece, len(pieces))
	for _, x := range pieces {
		todo <- x
	}
	close(todo)
	for range conns {
		s.r.m.ActiveStreams.Add(1)
		go func() {
			defer func() {
				s.r.m.ActiveStreams.Add(-1)
				<-s.r.sem
			}()
			for x := range todo {
				if s.ctx.Err() != nil || s.fetch(x.b, x.off) != nil {
					x.p.bad.Store(true)
				}
				x.p.reqs.Done()
			}
		}()
	}
	return parts, from
}

// fetch fills b from offset off with one request of its own.
func (s *stream) fetch(b []byte, off int64) error {
	body, cancel, err := s.open(off, off+int64(len(b)), time.Now().Add(s.r.cfg.Window))
	if err != nil {
		return err
	}
	defer cancel()
	defer body.Close()
	_, err = s.readBody(body, b, cancel)
	return err
}

// readBody fills b from body and returns how much came. The watchdog times each piece, not all of b: a slow remote
// that keeps sending is fine, one that stops is cut off.
func (s *stream) readBody(body io.Reader, b []byte, cut func()) (got int, err error) {
	window := s.r.cfg.Window
	wd := time.AfterFunc(window, cut)
	defer wd.Stop()
	acc := 0 // bytes since the last watchdog reset
	for got < len(b) && err == nil {
		var k int
		k, err = body.Read(b[got:])
		if k > 0 {
			s.firstAt.CompareAndSwap(0, time.Now().UnixNano())
			got += k
			if acc += k; acc >= pieceSize {
				wd.Reset(window) // a floor of pieceSize per window
				s.recv.Add(int64(acc))
				acc = 0
			}
		}
		if err == io.EOF && got < len(b) {
			err = io.ErrUnexpectedEOF
		} else if err == io.EOF {
			err = nil
		}
	}
	s.recv.Add(int64(acc))
	return got, err
}
