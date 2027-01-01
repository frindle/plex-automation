package tierfs

import (
	"bytes"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

// shorten writes m's manifest and chunk list again with a head 2 chunks shorter, as ops.shorten does.
func shorten(t *testing.T, mdir string, m *Manifest, data []byte) *Manifest {
	t.Helper()
	m2 := *m
	m2.HeadLen -= 2 * m.ChunkSize
	writeChunks(t, mdir, &m2, data)
	writeManifest(t, mdir, &m2)
	return &m2
}

func stubFds(stub string) int {
	n := 0
	ents, _ := os.ReadDir("/proc/self/fd")
	for _, e := range ents {
		if p, err := os.Readlink(filepath.Join("/proc/self/fd", e.Name())); err == nil && p == stub {
			n++
		}
	}
	return n
}

// The offloader may punch what the head gives up only once no handle has the old head. What it relies on:
// /head shows the loaded head_len, a handle with the old head keeps a stub fd /proc shows, and a handle
// opened later never reads the given-up range from the stub.
func TestFuseShortenedHead(t *testing.T) {
	e := startFuse(t, nil)
	head := func() string {
		resp, err := http.Get("http://" + e.srv.HTTPAddr() + "/head?name=" + e.m.Name())
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		b, _ := io.ReadAll(resp.Body)
		return strings.TrimSpace(string(b))
	}
	f := e.open()
	p := make([]byte, 1<<20)
	if _, err := f.ReadAt(p, 0); err != nil {
		t.Fatal(err)
	}
	m2 := shorten(t, e.mdir, e.m, e.data)
	if got := head(); got != fmt.Sprint(e.m.HeadLen) {
		t.Fatalf("/head before the reload = %q, want %d", got, e.m.HeadLen)
	}
	e.srv.Reload()
	if got := head(); got != fmt.Sprint(m2.HeadLen) {
		t.Fatalf("/head after the reload = %q, want %d", got, m2.HeadLen)
	}
	if n := stubFds(e.m.StubPath); n != 1 {
		t.Fatalf("the handle with the old head shows %d stub fds, want 1", n)
	}
	f.Close()
	waitFor(t, 5*time.Second, "the old handle's stub fd to go", func() bool { return stubFds(e.m.StubPath) == 0 })

	// what the punch leaves: zeros in [new head, old head)
	s, err := os.OpenFile(e.m.StubPath, os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	s.WriteAt(make([]byte, e.m.HeadLen-m2.HeadLen), m2.HeadLen)
	s.Close()
	g := e.open()
	p = make([]byte, e.m.HeadLen-m2.HeadLen+2<<20)
	if _, err := g.ReadAt(p, m2.HeadLen-1<<20); err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(p, e.data[m2.HeadLen-1<<20:e.m.HeadLen+1<<20]) {
		t.Fatal("wrong bytes across the range the head gave up")
	}
}

// An open that took the entry before the manifest was reloaded and opens the stub after it must not
// keep the old head: nothing in /proc showed it when the offloader looked.
func TestHandleOpenTakesTheReloadedHead(t *testing.T) {
	e := rvSetup(t, bigData(), "http://127.0.0.1:1", nil, nil)
	old := e.s.get(e.m.Name())
	m2 := shorten(t, e.mdir, e.m, e.data)
	e.s.Reload()
	h, err := e.s.openHandle(old)
	if err != nil {
		t.Fatal(err)
	}
	defer h.Release(nil)
	if h.m.HeadLen != m2.HeadLen || h.ck.base != m2.HeadLen {
		t.Fatalf("the handle has head_len %d, chunk base %d; loaded is %d", h.m.HeadLen, h.ck.base, m2.HeadLen)
	}
	if n := stubFds(e.m.StubPath); n != 1 {
		t.Fatalf("%d stub fds open, want 1", n)
	}
}

// A crash between the longer chunk list and the manifest with the short head, then a restart of tierfs: the
// file is listed with its old head, and the sums are the old list's. A list that does not end in it is refused.
func TestLongerChunkListBesideTheOldManifest(t *testing.T) {
	e := rvSetup(t, bigData(), "http://127.0.0.1:1", nil, nil)
	want := e.s.get(e.m.Name()).sums
	m2 := *e.m
	m2.HeadLen -= 2 * e.m.ChunkSize
	writeChunks(t, e.mdir, &m2, e.data)
	good, bad, _, err := scanManifests(e.mdir, e.s.cfg.StubRoots, nil)
	if l, ok := good[e.m.Name()]; err != nil || !ok || !slices.Equal(l.sums, want) {
		t.Fatalf("the longer list: err %v, bad %v", err, bad)
	}
	p := filepath.Join(e.mdir, e.m.ID+".chunks")
	b, _ := os.ReadFile(p)
	if err := os.WriteFile(p, append(b, make([]byte, 32)...), 0o600); err != nil {
		t.Fatal(err)
	}
	if good, _, _, _ := scanManifests(e.mdir, e.s.cfg.StubRoots, nil); len(good) != 0 {
		t.Fatal("a list that does not end in the manifest's was taken")
	}
}
