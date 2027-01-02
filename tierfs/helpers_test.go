package tierfs

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/hanwen/go-fuse/v2/fuse"
	"github.com/zeebo/blake3"
)

// scanPid is the fake pid that rvSetup's fake /proc marks as the scanner.
const scanPid = 4242

// fakeProc builds a /proc tree: pid -> {comm, ppid}.
func fakeProc(t testing.TB, procs map[uint32][2]string) string {
	t.Helper()
	root := t.TempDir()
	for pid, v := range procs {
		d := filepath.Join(root, strconv.Itoa(int(pid)))
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
		os.WriteFile(filepath.Join(d, "status"), []byte(fmt.Sprintf("Name:\t%s\nTgid:\t%d\nPid:\t%d\n", v[0], pid, pid)), 0o644)
		os.WriteFile(filepath.Join(d, "comm"), []byte(v[0]+"\n"), 0o644)
		os.WriteFile(filepath.Join(d, "stat"), []byte(fmt.Sprintf("%d (%s) S %s 1 1 0\n", pid, v[0], v[1])), 0o644)
	}
	return root
}

func ctxPid(pid uint32) context.Context {
	return fuse.NewContext(context.Background(), &fuse.Caller{Pid: pid})
}

func scanCtx() context.Context { return ctxPid(scanPid) }

// selfComm is this process's comm, as the kernel reports it.
func selfComm(t testing.TB) string {
	b, err := os.ReadFile("/proc/self/comm")
	if err != nil {
		t.Skip("no /proc")
	}
	return strings.TrimRight(string(b), "\n")
}

const (
	testUser   = "tester"
	testPass   = "s3cret-pass"
	testRemote = "/media/movie.mkv"
	testID     = "00112233445566aa"
	testMtime  = int64(1711393377123456789)
)

var (
	bigOnce sync.Once
	bigBuf  []byte
)

// randomData returns n deterministic pseudo-random bytes.
func randomData(n int, seed byte) []byte {
	b := make([]byte, n)
	var s [32]byte
	s[0] = seed
	rand.NewChaCha8(s).Read(b)
	return b
}

// bigData is the shared ~200 MB test file, generated once.
func bigData() []byte {
	bigOnce.Do(func() { bigBuf = randomData(200_000_000+12345, 7) })
	return bigBuf
}

type reqRec struct {
	start     int64
	cancelled bool
}

// rangeServer serves data with HTTP Range support and records what clients do.
type rangeServer struct {
	*httptest.Server
	data []byte

	requests  atomic.Int64
	cancelled atomic.Int64
	unauth    atomic.Int64
	// failFirst makes the first N requests answer 503.
	failFirst atomic.Int64
	// cutFirst makes the first N requests end mid-body.
	cutFirst atomic.Int64
	// ignoreRange answers 200 with the whole body.
	ignoreRange atomic.Bool
	// zero answers with zeros (a normal 206) for [zeroLo, zeroHi) in the
	// next zeroTimes requests whose range overlaps it.
	zeroLo, zeroHi, zeroTimes atomic.Int64
	// stopAt makes every body pause there while it is over 0, like a provider that is slow.
	stopAt atomic.Int64
	// slow is the pause before every 32 KiB of a body: each connection has its own top speed.
	slow atomic.Int64
	late atomic.Int64 // the time to the first byte of a body
	sent atomic.Int64 // bytes of all bodies
	// hangAt makes the next request that starts there wait until the client leaves.
	hangAt atomic.Int64
	live   atomic.Int64 // requests being answered now

	mu     sync.Mutex
	starts []int64
}

type errWriter struct {
	http.ResponseWriter
	failed atomic.Bool
	rs     *rangeServer
}

func (w *errWriter) Write(p []byte) (int, error) {
	time.Sleep(time.Duration(w.rs.slow.Load()))
	n, err := w.ResponseWriter.Write(p)
	w.rs.sent.Add(int64(n))
	if err != nil {
		w.failed.Store(true)
	}
	return n, err
}

func newRangeServer(t testing.TB, data []byte) *rangeServer {
	rs := &rangeServer{data: data}
	rs.Server = httptest.NewServer(http.HandlerFunc(rs.handle))
	t.Cleanup(rs.Server.Close)
	return rs
}

func (rs *rangeServer) handle(w http.ResponseWriter, r *http.Request) {
	if u, p, ok := r.BasicAuth(); !ok || u != testUser || p != testPass {
		rs.unauth.Add(1)
		http.Error(w, "unauthorized", http.StatusUnauthorized)
		return
	}
	if r.URL.Path != testRemote {
		http.NotFound(w, r)
		return
	}
	rs.requests.Add(1)
	rs.live.Add(1)
	defer rs.live.Add(-1)
	rs0, re0, haveRange := parseRange(r.Header.Get("Range"))
	if haveRange {
		rs.mu.Lock()
		rs.starts = append(rs.starts, rs0)
		rs.mu.Unlock()
	}
	if rs0 > 0 && rs.hangAt.CompareAndSwap(rs0, 0) {
		<-r.Context().Done()
		return
	}
	if rs.failFirst.Add(-1) >= 0 {
		http.Error(w, "busy", http.StatusServiceUnavailable)
		return
	}
	if rs.ignoreRange.Load() {
		r.Header.Del("Range")
	}
	if haveRange && rs.cutFirst.Add(-1) >= 0 {
		// Promise the full range, send part of it, then drop the connection.
		w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", rs0, re0, len(rs.data)))
		w.Header().Set("Content-Length", strconv.FormatInt(re0-rs0+1, 10))
		w.WriteHeader(http.StatusPartialContent)
		w.Write(rs.data[rs0 : rs0+min(re0-rs0+1, 300<<10)])
		w.(http.Flusher).Flush()
		panic(http.ErrAbortHandler)
	}
	time.Sleep(time.Duration(rs.late.Load()))
	ew := &errWriter{ResponseWriter: w, rs: rs}
	body := &maskedReader{Reader: bytes.NewReader(rs.data), stopAt: &rs.stopAt}
	if lo, hi := rs.zeroLo.Load(), rs.zeroHi.Load(); haveRange && hi > lo && rs0 < hi && re0 >= lo && rs.zeroTimes.Add(-1) >= 0 {
		body.lo, body.hi = lo, hi
	}
	http.ServeContent(ew, r, "movie.mkv", time.Time{}, body)
	if ew.failed.Load() {
		// The client went away mid-body. Wait for the server to notice and
		// cancel the request context, then record it.
		select {
		case <-r.Context().Done():
		case <-time.After(3 * time.Second):
		}
	}
	if r.Context().Err() != nil {
		rs.cancelled.Add(1)
	}
}

// zero makes the next `times` overlapping requests see zeros in [lo, hi).
func (rs *rangeServer) zero(lo, hi, times int64) {
	rs.zeroLo.Store(lo)
	rs.zeroHi.Store(hi)
	rs.zeroTimes.Store(times)
}

// maskedReader zero-fills [lo, hi) of what it reads, like a remote that has
// lost part of a file but still answers 206.
type maskedReader struct {
	*bytes.Reader
	lo, hi int64
	stopAt *atomic.Int64
}

func (m *maskedReader) Read(p []byte) (int, error) {
	pos, _ := m.Reader.Seek(0, io.SeekCurrent)
	for at := m.stopAt.Load(); at > 0 && pos+int64(len(p)) > at; at = m.stopAt.Load() {
		time.Sleep(5 * time.Millisecond)
	}
	n, err := m.Reader.Read(p)
	for i := 0; i < n; i++ {
		if q := pos + int64(i); q >= m.lo && q < m.hi {
			p[i] = 0
		}
	}
	return n, err
}

func parseRange(h string) (start, end int64, ok bool) {
	n, err := fmt.Sscanf(h, "bytes=%d-%d", &start, &end)
	return start, end, err == nil && n == 2
}

func (rs *rangeServer) reqCount() int { return int(rs.requests.Load()) }

func (rs *rangeServer) startOffsets() []int64 {
	rs.mu.Lock()
	defer rs.mu.Unlock()
	return append([]int64(nil), rs.starts...)
}

func waitFor(t testing.TB, d time.Duration, what string, cond func() bool) {
	t.Helper()
	end := time.Now().Add(d)
	for !cond() {
		if time.Now().After(end) {
			t.Fatalf("timed out waiting for %s", what)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// buildManifest sizes the head and tail the way the offloader does.
func buildManifest(size int64, stub string) *Manifest {
	const mib = 1 << 20
	head := (size/5 + mib) / mib * mib
	if head*5 < size { // keep it a ceiling
		head += mib
	}
	return &Manifest{
		V: 1, ID: testID, Ext: ".mkv", Size: size, MtimeNS: testMtime,
		HeadLen: head, TailLen: 32*mib + size%mib, ChunkSize: 4 * mib, StubPath: stub, RemotePath: testRemote,
	}
}

// writeStub makes a sparse stub: real bytes in head and tail, a hole between.
func writeStub(t testing.TB, m *Manifest, data []byte) {
	t.Helper()
	f, err := os.Create(m.StubPath)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if err := f.Truncate(m.Size); err != nil {
		t.Fatal(err)
	}
	if _, err := f.WriteAt(data[:m.HeadLen], 0); err != nil {
		t.Fatal(err)
	}
	if _, err := f.WriteAt(data[m.Size-m.TailLen:], m.Size-m.TailLen); err != nil {
		t.Fatal(err)
	}
}

// chunkSums hashes the middle of data the way the offloader does.
func chunkSums(m *Manifest, data []byte) []byte {
	var out []byte
	for off := m.HeadLen; off < m.MidEnd(); off += m.ChunkSize {
		s := blake3.Sum256(data[off:min(off+m.ChunkSize, m.MidEnd())])
		out = append(out, s[:]...)
	}
	return out
}

// writeChunks writes <id>.chunks and sets chunks_b3 on m.
func writeChunks(t testing.TB, dir string, m *Manifest, data []byte) {
	t.Helper()
	b := chunkSums(m, data)
	sum := blake3.Sum256(b)
	m.ChunksB3 = hex.EncodeToString(sum[:])
	if err := os.WriteFile(filepath.Join(dir, m.ID+".chunks"), b, 0o644); err != nil {
		t.Fatal(err)
	}
}

func writeManifest(t testing.TB, dir string, m *Manifest) string {
	t.Helper()
	b, _ := json.Marshal(m)
	p := filepath.Join(dir, m.ID+".json")
	tmp := p + ".tmp"
	if err := os.WriteFile(tmp, b, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(tmp, p); err != nil {
		t.Fatal(err)
	}
	return p
}

// fakeThread adds tid to a fakeProc tree as a thread of tgid, with its own comm.
func fakeThread(t testing.TB, root string, tid, tgid uint32, comm string) {
	t.Helper()
	d := filepath.Join(root, strconv.Itoa(int(tid)))
	if err := os.MkdirAll(d, 0o755); err != nil {
		t.Fatal(err)
	}
	os.WriteFile(filepath.Join(d, "status"), []byte(fmt.Sprintf("Name:\t%s\nTgid:\t%d\nPid:\t%d\n", comm, tgid, tid)), 0o644)
	os.WriteFile(filepath.Join(d, "comm"), []byte(comm+"\n"), 0o644)
}
