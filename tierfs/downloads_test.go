package tierfs

// Tests for readers that copy a whole offloaded file: a Plex Download at
// original quality (the server itself), a mobile sync or download transcode
// (a Plex Transcoder writing a client or sync container), and the media-share
// download (a web worker). None of them may be a bounded remote read.

import (
	"bytes"
	"sync"
	"syscall"
	"testing"
	"time"
)

const (
	syncPid  = 5002 // Plex Transcoder converting for a mobile sync
	shareA   = 5003 // media-share worker
	shareB   = 5004 // second media-share worker
	dlServer = 5005 // Plex Media Server serving an original-quality download
)

func dlEnv(t *testing.T) *wEnv {
	t.Helper()
	w := wSetup(t)
	proc := fakeProc(t, map[uint32][2]string{
		scanPid:   {"Plex Media Scan", "1"},
		playerPid: {"ffprobe", "1"},
		streamPid: {"Plex Transcoder", "1"},
		syncPid:   {"Plex Transcoder", "1"},
		shareA:    {"gunicorn", "1"},
		shareB:    {"python3", "1"},
		dlServer:  {"Plex Media Serv", "1"},
	})
	writeCmdline(t, proc, syncPid, syncArgs)
	writeCmdline(t, proc, streamPid, dashArgs)
	// The media-share workers are listed players: an unlisted reader reads the remote.
	w.s.class = newClassifier(proc, DefaultBackgroundComms).withPlayers([]string{"gunicorn", "python3"})
	return w
}

func TestClassifierDownloadReaders(t *testing.T) {
	w := dlEnv(t)
	for pid, want := range map[uint32]readerKind{
		syncPid:   readerStream, // mobile sync / download with transcode
		streamPid: readerStream,
		dlServer:  readerStream, // Plex Download at original quality
		shareA:    readerPlayer, // media share worker: waits for the promote
		shareB:    readerPlayer,
	} {
		if got := w.s.class.kind(ctxPid(pid)); got != want {
			t.Errorf("pid %d: kind = %v, want %v", pid, got, want)
		}
	}
}

// A sync transcode asks for the promote on its first read, even when it reads
// the index at the end of the file first, and never reads the middle remotely.
func TestDownloadSyncTranscodeWantsAndWaits(t *testing.T) {
	w := dlEnv(t)
	h := w.open(t)
	if _, errno := w.readAs(ctxPid(syncPid), h, w.m.Size-4096, 4096); errno != 0 {
		t.Fatal(errno)
	}
	if got := w.wants(t); len(got) != 1 || got[0] != w.m.HeadLen {
		t.Fatalf("wants = %v, want one at %d", got, w.m.HeadLen)
	}
	off := w.m.HeadLen + 100
	done := make(chan syscall.Errno, 1)
	var got []byte
	go func() {
		var e syscall.Errno
		got, e = w.readAs(ctxPid(syncPid), h, off, 4096)
		done <- e
	}()
	select {
	case e := <-done:
		t.Fatalf("mid read returned before the promote: %v", e)
	case <-time.After(300 * time.Millisecond):
	}
	w.promoteChunk(t, w.m.HeadLen)
	if e := <-done; e != 0 || !bytes.Equal(got, w.data[off:off+4096]) {
		t.Fatalf("errno %v", e)
	}
	if w.rs.reqCount() != 0 {
		t.Errorf("sync read made %d remote requests", w.rs.reqCount())
	}
}

// Two media-share downloads and a stream of the same file at once. A whole-file
// reader that is not a Plex process asks for the promote when it reaches the end
// of the head, waits for the fill, and reads every byte from the stub.
func TestDownloadsAndStreamTogether(t *testing.T) {
	w := dlEnv(t)
	const chunks = 4
	hd := []*handle{w.open(t), w.open(t), w.open(t)}
	pids := []uint32{shareA, shareB, streamPid}
	end := w.m.HeadLen + chunks*w.m.ChunkSize

	var wg sync.WaitGroup
	errs := make([]string, len(hd))
	for i := range hd {
		wg.Add(1)
		go func() {
			defer wg.Done()
			const blk = 4 << 20
			for off := int64(0); off < end; off += blk {
				n := min(blk, end-off)
				b, errno := w.readAs(ctxPid(pids[i]), hd[i], off, n)
				if errno != 0 {
					errs[i] = errno.Error()
					return
				}
				if !bytes.Equal(b, w.data[off:off+n]) {
					errs[i] = "wrong bytes"
					return
				}
			}
		}()
	}
	// The promote runs on the test goroutine, one chunk at a time, once the first want
	// has been written. The readers are joined before the test ends, whatever happens.
	defer wg.Wait()
	deadline := time.Now().Add(15 * time.Second)
	for i := int64(0); i < chunks; i++ {
		for len(w.wants(t)) == 0 {
			if time.Now().After(deadline) {
				t.Fatal("no reader asked for the promote")
			}
			time.Sleep(10 * time.Millisecond)
		}
		time.Sleep(60 * time.Millisecond)
		w.promoteChunk(t, w.m.HeadLen+i*w.m.ChunkSize)
	}
	wg.Wait()
	for i, e := range errs {
		if e != "" {
			t.Errorf("reader %d (pid %d): %s", i, pids[i], e)
		}
	}
	if w.rs.reqCount() != 0 {
		t.Errorf("downloads made %d remote requests", w.rs.reqCount())
	}
}

// A live-switch row (m.Pending, substitutes in place) is read by every non-background
// reader as a remote read: there is no promote to wait for, so a download of such a row
// is served from the remote, with the same bytes. This pins that known behaviour.
func TestDownloadOfPendingRowReadsRemote(t *testing.T) {
	w := dlEnv(t)
	h := w.open(t)
	h.m.Pending = true
	off := w.m.HeadLen + 100
	b, errno := w.readAs(ctxPid(shareA), h, off, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("errno %v", errno)
	}
	if w.rs.reqCount() == 0 {
		t.Error("a pending row was not read from the remote")
	}
	if got := w.wants(t); len(got) != 0 {
		t.Errorf("a pending row asked for a promote: %v", got)
	}
}
