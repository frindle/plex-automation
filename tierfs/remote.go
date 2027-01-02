package tierfs

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/zeebo/blake3"
)

// unitSize is the read unit when a stream has no chunk list to check against.
const unitSize = 256 << 10

// pieceSize is the read size between watchdog resets.
const pieceSize = 64 << 10

var (
	errStreamClosed = errors.New("stream closed")
	// errSlotTimeout means no stream slot freed up within SlotWait.
	errSlotTimeout = errors.New("no stream slot became free in time")
	// errRemoteRetrying: a remote-first read (remoteFirstKey) gives way at the remote's first error.
	errRemoteRetrying = errors.New("the remote failed and is being retried")
	// ErrNoRoom means the stream is full and a new one should be started.
	errOutOfWindow = errors.New("offset outside stream window")
)

var chunkPool sync.Pool

func getBuf(n int) *[]byte {
	if v, ok := chunkPool.Get().(*[]byte); ok && cap(*v) >= n {
		return v
	}
	b := make([]byte, n)
	return &b
}

// chunkCheck describes the verified middle: chunk k covers
// [base+k*size, base+(k+1)*size) and must hash to sums[k].
type chunkCheck struct {
	base, size int64
	sums       [][32]byte
	pending    bool // no sums yet: a zero run is fetched once more, then served (see run)
}

// zeroRun is the shortest run of zero bytes taken as a provider-less segment
// (AltMount zero-fills what it cannot fetch).
const zeroRun = 128 << 10

// edgeZeros is how many zero bytes at a chunk's edge are taken as a lost segment's when the bytes beyond
// the edge are not in the stream.
const edgeZeros = 16

// hasZeroRun reports whether b holds zeroRun or more zero bytes in a row.
func hasZeroRun(b []byte) bool {
	run := 0
	for _, c := range b {
		if c != 0 {
			run = 0
			continue
		}
		if run++; run >= zeroRun {
			return true
		}
	}
	return false
}

// zeroEnds counts the zero bytes b starts and ends with.
func zeroEnds(b []byte) (lead, trail int) {
	for lead < len(b) && b[lead] == 0 {
		lead++
	}
	for trail < len(b) && b[len(b)-1-trail] == 0 {
		trail++
	}
	return lead, trail
}

// alignDown moves off to the start of the chunk that contains it.
func (c *chunkCheck) alignDown(off int64) int64 {
	return c.base + (off-c.base)/c.size*c.size
}

// badChunkError means a chunk failed verification twice.
type badChunkError struct{ Offset int64 }

func (e *badChunkError) Error() string {
	return fmt.Sprintf("chunk at offset %d failed verification", e.Offset)
}

// RemoteConfig configures the HTTP range client shared by all handles.
type RemoteConfig struct {
	Base        string        // e.g. http://altmount:8080
	User, Pass  string        // basic auth, optional
	ReadAhead   int64         // bytes buffered ahead of the reader per stream
	MaxStreams  int           // global cap on open remote streams
	Window      time.Duration // how long to retry before giving up (EIO)
	IdleTimeout time.Duration // an unused stream gives up its slot after this
	SlotWait    time.Duration // how long a reader may wait for a free stream slot (EIO after)
	BackKeep    int64         // bytes kept behind the reader for reordered reads
}

// Remote makes ranged HTTP requests and owns the global stream cap.
type Remote struct {
	cfg    RemoteConfig
	base   *url.URL
	client *http.Client
	sem    chan struct{}
	m      *Metrics

	actMu  sync.Mutex
	active map[*stream]struct{}
}

// NewRemote validates the config and builds the client.
func NewRemote(cfg RemoteConfig, m *Metrics) (*Remote, error) {
	u, err := url.Parse(cfg.Base)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return nil, errors.New("remote base must be an http(s) URL")
	}
	if u.User != nil { // never keep credentials inside a URL we might log
		if cfg.User == "" {
			cfg.User = u.User.Username()
			cfg.Pass, _ = u.User.Password()
		}
		u.User = nil
	}
	if cfg.ReadAhead <= 0 {
		cfg.ReadAhead = 32 << 20
	}
	if cfg.MaxStreams <= 0 {
		cfg.MaxStreams = 16
	}
	if cfg.Window <= 0 {
		cfg.Window = 10 * time.Second
	}
	if cfg.SlotWait <= 0 {
		cfg.SlotWait = 20 * time.Second
	}
	if cfg.IdleTimeout <= 0 {
		cfg.IdleTimeout = 30 * time.Second
	}
	if cfg.BackKeep <= 0 {
		cfg.BackKeep = 8 << 20
	}
	if m == nil {
		m = &Metrics{}
	}
	tr := &http.Transport{
		Proxy:               http.ProxyFromEnvironment,
		DialContext:         (&net.Dialer{Timeout: 5 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
		TLSHandshakeTimeout: 5 * time.Second,
		MaxIdleConnsPerHost: cfg.MaxStreams + 2,
		IdleConnTimeout:     60 * time.Second,
		DisableCompression:  true, // ranges must be byte-exact
	}
	return &Remote{cfg: cfg, base: u, client: &http.Client{Transport: tr}, sem: make(chan struct{}, cfg.MaxStreams), m: m, active: map[*stream]struct{}{}}, nil
}

func (r *Remote) urlFor(remotePath string) string {
	u := *r.base
	u.Path = strings.TrimRight(r.base.Path, "/") + remotePath
	u.RawPath = ""
	return u.String()
}

// parkedEvictAfter is how long a stream must sit with a full buffer and no
// reader before another reader may take its slot.
const parkedEvictAfter = 500 * time.Millisecond

func (r *Remote) track(s *stream) {
	r.actMu.Lock()
	r.active[s] = struct{}{}
	r.actMu.Unlock()
}

func (r *Remote) untrack(s *stream) {
	r.actMu.Lock()
	delete(r.active, s)
	r.actMu.Unlock()
}

// evictParked cancels the longest-idle parked stream, if any.
func (r *Remote) evictParked(waiter *stream) {
	r.actMu.Lock()
	defer r.actMu.Unlock()
	var victim *stream
	for s := range r.active {
		if s == waiter || !s.parked.Load() || time.Since(time.Unix(0, s.lastUse.Load())) < parkedEvictAfter {
			continue
		}
		if victim == nil || s.lastUse.Load() < victim.lastUse.Load() {
			victim = s
		}
	}
	if victim != nil {
		victim.cancel()
	}
}

// Close cancels every stream still holding a slot, waits (briefly) for their goroutines to
// finish, and drops idle connections. A stream charges the background budget file while it
// receives, so none may outlive the server.
func (r *Remote) Close() {
	r.actMu.Lock()
	live := make([]*stream, 0, len(r.active))
	for s := range r.active {
		live = append(live, s)
	}
	r.actMu.Unlock()
	for _, s := range live {
		s.Close()
	}
	deadline := time.After(2 * time.Second)
	for _, s := range live {
		select {
		case <-s.done:
		case <-deadline:
		}
	}
	r.client.CloseIdleConnections()
}

type chunk struct {
	off  int64
	buf  *[]byte
	n    int
	lost bool // pending manifest: a zero run touches it that may be a lost segment (readAt, noZerosKey)
	open bool // pending manifest: it ends in zeros, and the chunk after it is not here yet
}

// stream is one sequential remote read: a single HTTP range request kept
// open and read ahead into a bounded buffer, retried on errors. Cancelling it
// closes the connection at once.
type stream struct {
	r      *Remote
	id     string // manifest id, for logs only
	url    string
	start  int64
	limit  int64 // exclusive end of the range this stream may fetch
	ck     *chunkCheck
	ctx    context.Context
	cancel context.CancelFunc

	dataSig chan struct{} // producer -> reader
	roomSig chan struct{} // reader -> producer
	lastUse atomic.Int64
	queued  atomic.Bool   // waiting for a slot under the stream cap
	parked  atomic.Bool   // buffer full, waiting for the reader
	frozen  atomic.Bool   // kept only for a read that comes back: fetch nothing more (see handle.demoteStream)
	recv    atomic.Int64  // bytes received, in pieces, for stall detection
	reqs    atomic.Int64  // requests sent
	conns   atomic.Int64  // connections of the last burst, or 1 for a new stream without one, until logged (logSlow)
	failing atomic.Bool   // the last fetch failed and is being retried
	done    chan struct{} // closed when the producer goroutine exits

	slotAt, firstAt, lastAt atomic.Int64 // when it got its slot, its first byte and its last verified chunk (logSlow)

	budget    *byteBudget   // charged with every byte received (nil: not a background reader's)
	dead      [][2]int64    // ranges a live test reads as gone (testDeadPath): zero-filled as they arrive
	warm      bool          // started ahead of any reader; no slot deadline until attached
	attached  atomic.Bool   // a reader has called readAt
	attachSig chan struct{} // first reader -> acquire

	mu     sync.Mutex
	chunks []chunk
	low    int64 // first retained byte
	end    int64 // one past the last fetched byte
	maxPos int64 // furthest byte the reader has asked for
	want   int64 // furthest byte a remote-first read needs verified (past the read-ahead)
	viewer int64 // the same, for those reads alone: what is missing of it comes as a burst
	err    error
}

// newStream starts fetching [start, limit) of remotePath in the background.
func (r *Remote) newStream(id, remotePath string, start, limit int64) *stream {
	return r.newVerifiedStream(id, remotePath, start, limit, nil)
}

// newVerifiedStream is newStream with every chunk checked against ck before
// it is made readable. start must be chunk-aligned when ck is set.
func (r *Remote) newVerifiedStream(id, remotePath string, start, limit int64, ck *chunkCheck) *stream {
	return r.startStream(id, remotePath, start, limit, ck, false, nil, 0)
}

// startStream starts the producer. A warm stream (pre-warm, no reader yet) has
// no slot deadline until its first reader attaches. viewer: how far the remote-first read it is made for needs it.
func (r *Remote) startStream(id, remotePath string, start, limit int64, ck *chunkCheck, warm bool, budget *byteBudget, viewer int64) *stream {
	ctx, cancel := context.WithCancel(context.Background())
	s := &stream{
		r: r, id: id, url: r.urlFor(remotePath), start: start, limit: limit, ck: ck,
		ctx: ctx, cancel: cancel,
		dataSig: make(chan struct{}, 1), roomSig: make(chan struct{}, 1), done: make(chan struct{}),
		attachSig: make(chan struct{}, 1), warm: warm, budget: budget,
		low: start, end: start, maxPos: start, viewer: viewer,
		dead: deadSpans(testDeadPath(), id),
	}
	if len(s.dead) > 0 {
		log.Printf("stream %s: TEST, %d stretch(es) read as gone", id, len(s.dead))
	}
	s.touch()
	go s.run()
	return s
}

// alive reports whether the stream can still fetch or serve more.
func (s *stream) alive() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.err == nil && s.ctx.Err() == nil
}

func (s *stream) touch() { s.lastUse.Store(time.Now().UnixNano()) }

func notify(c chan struct{}) {
	select {
	case c <- struct{}{}:
	default:
	}
}

func (s *stream) finish(err error) {
	s.mu.Lock()
	if s.err == nil {
		s.err = err
	}
	s.mu.Unlock()
	notify(s.dataSig)
}

// Close cancels the in-flight request and frees the stream's slot.
func (s *stream) Close() {
	s.cancel()
	s.finish(errStreamClosed)
}

// freeze stops the stream fetching more than it already has; it keeps its slot
// and what it holds until unfreeze, or Close.
func (s *stream) freeze() { s.frozen.Store(true) }

// unfreeze lets a frozen stream fetch again.
func (s *stream) unfreeze() {
	if s.frozen.CompareAndSwap(true, false) {
		notify(s.roomSig)
	}
}

// covers reports whether reading at off can be served by this stream without
// restarting it: off is at or after the oldest retained byte and not further
// ahead than the read-ahead window.
func (s *stream) covers(off int64) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if off < s.low || off >= s.end+s.r.cfg.ReadAhead {
		return false
	}
	return s.err == nil || off < s.end
}

func (s *stream) open(off, limit int64, deadline time.Time) (io.ReadCloser, context.CancelFunc, error) {
	rctx, cancel := context.WithCancel(s.ctx)
	t := time.AfterFunc(time.Until(deadline), cancel)
	defer t.Stop()
	req, err := http.NewRequestWithContext(rctx, http.MethodGet, s.url, nil)
	if err != nil {
		cancel()
		return nil, nil, errors.New("bad request")
	}
	req.Header.Set("Range", fmt.Sprintf("bytes=%d-%d", off, limit-1))
	if s.r.cfg.User != "" || s.r.cfg.Pass != "" {
		req.SetBasicAuth(s.r.cfg.User, s.r.cfg.Pass)
	}
	t0 := time.Now()
	s.r.m.RemoteReqs.Add(1)
	s.reqs.Add(1)
	resp, err := s.r.client.Do(req)
	if err != nil {
		cancel()
		var ue *url.Error
		if errors.As(err, &ue) {
			err = ue.Err // the url.Error text would carry the full URL
		}
		return nil, nil, fmt.Errorf("request failed: %w", err)
	}
	s.r.m.ObserveTTFB(time.Since(t0))
	fail := func(format string, a ...any) (io.ReadCloser, context.CancelFunc, error) {
		resp.Body.Close()
		cancel()
		return nil, nil, fmt.Errorf(format, a...)
	}
	if resp.StatusCode != http.StatusPartialContent {
		return fail("remote status %d (want 206)", resp.StatusCode)
	}
	cr := resp.Header.Get("Content-Range") // bytes first-last/total
	if want := "bytes " + strconv.FormatInt(off, 10) + "-"; !strings.HasPrefix(cr, want) {
		return fail("remote returned the wrong range")
	}
	if resp.ContentLength >= 0 && resp.ContentLength != limit-off {
		return fail("remote returned %d bytes, want %d", resp.ContentLength, limit-off)
	}
	return resp.Body, cancel, nil
}

// waitRoom blocks while the buffer is full. It returns false when the stream
// was cancelled or has been idle too long.
func (s *stream) waitRoom() bool {
	idle := s.r.cfg.IdleTimeout
	for {
		s.mu.Lock()
		room := !s.frozen.Load() && (s.end-s.maxPos < s.r.cfg.ReadAhead || s.end < s.want)
		s.mu.Unlock()
		if room {
			s.parked.Store(false)
			return true
		}
		s.parked.Store(true)
		t := time.NewTimer(idle / 4)
		select {
		case <-s.roomSig:
		case <-s.ctx.Done():
			t.Stop()
			s.parked.Store(false)
			return false
		case <-t.C:
			if time.Since(time.Unix(0, s.lastUse.Load())) > idle {
				s.cancel()
				return false
			}
		}
		t.Stop()
	}
}

// acquire waits for a slot under the stream cap. While it waits, it asks for
// streams that are only parked (buffer full, reader gone quiet) to give theirs
// up, so a paused player cannot starve a new reader.
func (s *stream) acquire() bool {
	s.queued.Store(true)
	defer s.queued.Store(false)
	t := time.NewTicker(100 * time.Millisecond)
	defer t.Stop()
	var limit *time.Timer
	var limitC <-chan time.Time
	startLimit := func() {
		limit = time.NewTimer(s.r.cfg.SlotWait)
		limitC = limit.C
	}
	defer func() {
		if limit != nil {
			limit.Stop()
		}
	}()
	if !s.warm {
		startLimit()
	}
	for {
		select {
		case <-s.attachSig:
			// First reader of a warm stream: its wait starts now, not when
			// the warm stream was queued.
			if limit == nil {
				startLimit()
			}
		case s.r.sem <- struct{}{}:
			s.r.track(s)
			return true
		case <-s.ctx.Done():
			return false
		case <-limitC:
			s.r.m.SlotTimeouts.Add(1)
			log.Printf("stream %s: no slot after %v; %d of %d streams active", s.id, s.r.cfg.SlotWait, s.r.m.ActiveStreams.Load(), s.r.cfg.MaxStreams)
			s.finish(errSlotTimeout)
			return false
		case <-t.C:
			s.r.evictParked(s)
		}
	}
}

func (s *stream) run() {
	defer close(s.done)
	defer s.cancel() // what a burst still loads is for nobody
	defer s.finish(errStreamClosed)
	if !s.acquire() {
		return
	}
	s.slotAt.Store(time.Now().UnixNano())
	s.r.m.ActiveStreams.Add(1)
	defer func() {
		s.r.m.ActiveStreams.Add(-1)
		s.r.untrack(s)
		<-s.r.sem
	}()

	prevTrail := -1 // pending manifest: the zeros the chunk before ended in, -1 with none before
	var body io.ReadCloser
	var cancelReq context.CancelFunc
	closeBody := func() {
		if body != nil {
			body.Close()
			cancelReq()
			body = nil
		}
	}
	defer closeBody()

	window := s.r.cfg.Window
	var failStart time.Time
	refetched := int64(-1) // chunk offset that already had its one refetch
	backoff := 250 * time.Millisecond
	var parts map[int64]*part // what a burst fetches, up to burstEnd
	burstEnd := int64(0)
	// failed handles one error. It returns false when the stream is done.
	failed := func(err error, began time.Time) bool {
		if s.ctx.Err() != nil {
			return false
		}
		s.r.m.RemoteErrors.Add(1)
		log.Printf("stream %s: remote error: %v", s.id, err)
		s.failing.Store(true)
		notify(s.dataSig)
		closeBody()
		if failStart.IsZero() {
			failStart = began
		}
		remaining := window - time.Since(failStart)
		if remaining <= 0 {
			s.finish(fmt.Errorf("remote unavailable: %w", err))
			return false
		}
		d := min(backoff, remaining)
		backoff = min(backoff*2, 2*time.Second)
		select {
		case <-time.After(d):
			return true
		case <-s.ctx.Done():
			return false
		}
	}

	for {
		if !s.waitRoom() {
			return
		}
		s.mu.Lock()
		end, viewer := s.end, s.viewer
		s.mu.Unlock()
		if end >= s.limit {
			return
		}
		began := time.Now()
		if viewer > end && end >= burstEnd && s.ck != nil {
			from := end
			if body != nil { // the open request brings this chunk: a new one would wait for its first byte again
				from = min(end+s.ck.size, s.limit)
			}
			parts, burstEnd = s.burst(from, viewer)
		}
		p := parts[end]
		if p != nil {
			closeBody() // it stands at another place by now
			delete(parts, end)
			p.reqs.Wait() // ends at once when the stream is closed
			if s.ctx.Err() != nil {
				return
			}
			if p.bad.Load() {
				p, began = nil, time.Now() // the retries have their whole window
			}
		}
		if body == nil && p == nil {
			dl := began.Add(window)
			if !failStart.IsZero() {
				dl = failStart.Add(window)
				if m := began.Add(time.Second); dl.Before(m) {
					dl = m
				}
			}
			if s.reqs.Load() == 0 {
				s.conns.Store(1)
			}
			b, c, err := s.open(end, s.limit, dl)
			if err != nil {
				if !failed(err, began) {
					return
				}
				continue
			}
			body, cancelReq = b, c
		}
		unit := int64(unitSize)
		if s.ck != nil {
			unit = s.ck.size
		}
		n := int(min(unit, s.limit-end))
		var bp *[]byte
		if p != nil {
			bp = p.buf
		} else {
			bp = getBuf(n)
		}
		got, err := n, error(nil)
		if p == nil {
			got, err = s.readBody(body, (*bp)[:n], cancelReq)
		}
		if s.budget != nil {
			s.budget.Charge(int64(got)) // what the remote sent, whether or not it is used
		}
		if err != nil {
			chunkPool.Put(bp)
			if !failed(err, began) {
				return
			}
			continue
		}
		zeroDead(s.dead, end, (*bp)[:n])
		lost := false
		if s.ck != nil && s.ck.pending {
			if hasZeroRun((*bp)[:n]) {
				// No hash to check against yet. A zero run may be a segment the provider
				// lost (AltMount zero-fills it) or real zeros in the media: ask once more, then
				// serve what comes back. Zeros alone never fail a read.
				if refetched != end {
					refetched = end
					chunkPool.Put(bp)
					closeBody()
					log.Printf("stream %s: chunk at %d holds a zero run, fetching again", s.id, end)
					continue
				}
				s.r.m.PendingZeroRuns.Add(1)
				lost = true
			}
		} else if s.ck != nil {
			k := (end - s.ck.base) / s.ck.size
			if k < 0 || k >= int64(len(s.ck.sums)) || blake3.Sum256((*bp)[:n]) != s.ck.sums[k] {
				chunkPool.Put(bp)
				closeBody()
				if refetched != end { // one fresh request for this chunk
					refetched = end
					log.Printf("stream %s: chunk at %d failed verification, fetching again", s.id, end)
					continue
				}
				s.finish(&badChunkError{Offset: end})
				return
			}
		}
		failStart, backoff = time.Time{}, 250*time.Millisecond
		s.failing.Store(false)
		s.mu.Lock()
		open := false
		if s.ck != nil && s.ck.pending { // the edge of two chunks may cut a segment
			lead, trail := zeroEnds((*bp)[:n])
			cut := lead > 0 && prevTrail+lead >= zeroRun
			if len(s.chunks) > 0 {
				prev := &s.chunks[len(s.chunks)-1]
				prev.lost, prev.open = prev.lost || cut, false
			}
			last := end+int64(n) >= s.limit
			lost = lost || cut || prevTrail < 0 && lead >= edgeZeros || last && trail >= edgeZeros
			open = trail > 0 && !last
			prevTrail = trail
		}
		s.chunks = append(s.chunks, chunk{off: end, buf: bp, n: n, lost: lost, open: open})
		s.end += int64(n)
		s.mu.Unlock()
		s.lastAt.Store(time.Now().UnixNano())
		notify(s.dataSig)
	}
}

// remoteFirstKey marks the context of a remote-first player read: it does not wait out the
// remote's retry window, as the promote it falls back to retries the same remote itself. Its value
// (int64) is where the remote must be verified up to before the read is served (handle.cueThrough).
type remoteFirstKey struct{}

// burstKey marks a remote-first read that may have a burst: not one right behind a chunk the promote listed first.
type burstKey struct{}

// noZerosKey marks the context of a read that fails on a chunk of a pending manifest that may hold a lost
// segment's zeros, as every remote-first read does: a promote tells it and brings the bytes (handle.sure).
type noZerosKey struct{}

// readAt fills p with the bytes at [off, off+len(p)), waiting for the
// producer as needed. It never returns partial data: it is all of p or an
// error. errOutOfWindow means off is behind the retained data.
func (s *stream) readAt(ctx context.Context, p []byte, off int64) error {
	through, quick := ctx.Value(remoteFirstKey{}).(int64)
	sure := quick || ctx.Value(noZerosKey{}) != nil
	s.touch()
	if s.attached.CompareAndSwap(false, true) {
		notify(s.attachSig)
	}
	need := off + int64(len(p))
	upto := need // verified up to here before p is served
	if through > upto {
		upto = min(through, s.limit)
	}
	here := upto // in the stream before p is served
	stall := s.r.cfg.Window + 2*time.Second
	timer := time.NewTimer(stall)
	defer timer.Stop()
	lastEnd := int64(-1)
	lastRecv := int64(-1)
	for {
		s.mu.Lock()
		if off < s.low {
			s.mu.Unlock()
			return errOutOfWindow
		}
		if need > s.maxPos {
			s.maxPos = need
		}
		if here > s.want {
			s.want = here
		}
		if ctx.Value(burstKey{}) != nil && here > s.viewer {
			s.viewer = here
		}
		if s.end >= here {
			more := false
			for _, c := range s.chunks {
				if !sure || c.off >= upto || c.off+int64(c.n) <= off {
					continue
				}
				if c.lost {
					s.mu.Unlock()
					return &badChunkError{Offset: c.off}
				}
				more = more || c.open
			}
			if more { // only the next chunk tells whether its last zeros are a lost segment's
				here = s.end + 1
				s.mu.Unlock()
				continue
			}
			s.copyOut(p, off)
			s.trim()
			s.mu.Unlock()
			notify(s.roomSig)
			return nil
		}
		if s.err != nil {
			err := s.err
			s.mu.Unlock()
			return err
		}
		if quick && s.failing.Load() {
			s.mu.Unlock()
			return errRemoteRetrying
		}
		end := s.end
		s.mu.Unlock()
		notify(s.roomSig)
		if rv := s.recv.Load(); end != lastEnd || rv != lastRecv || s.queued.Load() {
			// progress, or waiting for a slot, resets the stall timer
			lastEnd, lastRecv = end, rv
			if !timer.Stop() {
				select {
				case <-timer.C:
				default:
				}
			}
			timer.Reset(stall)
		}
		select {
		case <-s.dataSig:
		case <-ctx.Done():
			return ctx.Err()
		case <-timer.C:
			if rv := s.recv.Load(); s.queued.Load() || rv != lastRecv {
				lastRecv = rv
				timer.Reset(stall)
				continue
			}
			return errors.New("remote stalled")
		}
	}
}

// copyOut copies [off, off+len(p)) out of the chunks. s.mu must be held.
func (s *stream) copyOut(p []byte, off int64) {
	pos := off
	for _, c := range s.chunks {
		cend := c.off + int64(c.n)
		if cend <= pos {
			continue
		}
		if c.off > pos || len(p) == int(pos-off) {
			break
		}
		n := copy(p[pos-off:], (*c.buf)[pos-c.off:c.n])
		pos += int64(n)
		if pos-off == int64(len(p)) {
			break
		}
	}
}

// trim drops chunks that are far enough behind the reader. s.mu must be held.
func (s *stream) trim() {
	cut := s.maxPos - s.r.cfg.BackKeep
	i := 0
	for i < len(s.chunks) && s.chunks[i].off+int64(s.chunks[i].n) <= cut {
		chunkPool.Put(s.chunks[i].buf)
		s.chunks[i].buf = nil
		i++
	}
	if i > 0 {
		s.chunks = append(s.chunks[:0], s.chunks[i:]...)
	}
	if len(s.chunks) > 0 {
		s.low = s.chunks[0].off
	} else {
		s.low = s.end
	}
}
