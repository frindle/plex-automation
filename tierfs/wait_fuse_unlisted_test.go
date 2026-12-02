package tierfs

import (
	"bytes"
	"testing"
	"time"
)

// Over a real mount: the test process is listed nowhere, so its middle read
// comes straight from the remote, does not wait and writes no want.
func TestFuseUnlistedReaderDoesNotWaitAndWritesNoWant(t *testing.T) {
	e := startFuse(t, func(c *Config) {
		c.BackgroundComms = []string{"no-such-comm"}
		c.PlayerComms = nil
		c.WaitTimeout = 200 * time.Millisecond
	})
	f := e.open()
	off := e.m.HeadLen + 2*e.m.ChunkSize
	p := make([]byte, 4096)
	done := make(chan error, 1)
	go func() { _, err := f.ReadAt(p, off); done <- err }()
	select {
	case err := <-done:
		if err != nil || !bytes.Equal(p, e.data[off:off+4096]) {
			t.Fatalf("read: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("an unlisted reader waited for a promote")
	}
	if e.rs.reqCount() == 0 {
		t.Error("the middle did not come from the remote")
	}
	for _, ev := range readEvents(t, e.events) {
		if ev.Ev == "want" {
			t.Fatalf("an unlisted reader wrote a want: %+v", ev)
		}
	}
}
