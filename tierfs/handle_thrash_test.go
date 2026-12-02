package tierfs

import (
	"bytes"
	"testing"
)

// Two read positions on one fd (a non-interleaved container, or an index read
// in the middle while playing) must not tear down the stream on every read.
func TestHandleAlternatingOffsetsDoNotThrashStream(t *testing.T) {
	data := randomData(120<<20+1234, 7)
	rs := newRangeServer(t, data)
	e := rvSetup(t, data, rs.URL, nil, nil)
	h := e.open(t)
	a := e.m.HeadLen + e.m.ChunkSize + 7
	b := e.m.MidEnd() - e.m.ChunkSize - 7
	before := e.s.remote.m.RemoteReqs.Load()
	for i := 0; i < 20; i++ {
		off := a
		if i%2 == 1 {
			off = b
		}
		got, errno := e.read(h, off, 4096)
		if errno != 0 {
			t.Fatalf("i=%d errno %d", i, errno)
		}
		if !bytes.Equal(got, data[off:off+4096]) {
			t.Fatalf("i=%d wrong bytes", i)
		}
	}
	if d := e.s.remote.m.RemoteReqs.Load() - before; d > 4 {
		t.Fatalf("stream thrash: %d remote requests for 20 alternating reads", d)
	}
}
