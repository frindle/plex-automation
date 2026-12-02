package tierfs

import (
	"bytes"
	"os"
	"testing"
)

// A promote that rebuilds a damaged stub renames a new sparse file over the
// stub path and then fills the middle into the new inode. A handle opened
// before the rename must read the new inode, not serve the old one's holes.
func TestOpenHandleStubInodeReplaced(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	mid := w.m.HeadLen + 3*w.m.ChunkSize
	tmp := w.m.StubPath + ".new"
	nf, err := os.Create(tmp)
	if err != nil {
		t.Fatal(err)
	}
	nf.Truncate(w.m.Size)
	nf.WriteAt(w.data[:w.m.HeadLen], 0)
	nf.WriteAt(w.data[w.m.Size-w.m.TailLen:], w.m.Size-w.m.TailLen)
	nf.Close()
	if err := os.Rename(tmp, w.m.StubPath); err != nil {
		t.Fatal(err)
	}
	w.promoteChunk(t, mid) // writes into the NEW inode and lists it in .fill
	b, errno := w.readAs(ctxPid(playerPid), h, mid, 4096)
	if errno != 0 {
		t.Fatalf("read failed: errno %d", errno)
	}
	if !bytes.Equal(b, w.data[mid:mid+4096]) {
		t.Fatalf("handle served wrong bytes (zeros=%v) with no error", bytes.Equal(b, make([]byte, 4096)))
	}
}
