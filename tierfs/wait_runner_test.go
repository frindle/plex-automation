package tierfs

// Tests for the reads that skip the wait on the promote: the runner is paused, or no promote
// ever started a fill file.

import (
	"bytes"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

func TestWaitRunnerPausedGoesToRemoteAtOnce(t *testing.T) {
	w := bgSetup(t)
	pause := filepath.Join(t.TempDir(), "runner.paused")
	if err := os.WriteFile(pause, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	w.s.cfg.RunnerPauseFile = pause
	w.s.cfg.NoFill = time.Hour // only the pause file may cut this wait short
	w.s.cfg.FillStall = 30 * time.Minute
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	start := time.Now()
	b, errno := w.readAs(ctxPid(streamPid), h, off+100, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off+100:off+100+4096]) {
		t.Fatalf("errno %v", errno)
	}
	if el := time.Since(start); el > 5*time.Second {
		t.Errorf("took %v", el)
	}
	if got := w.wants(t); len(got) == 0 {
		t.Error("the want must still go out, for a runner that resumes")
	}
	if w.s.m.PausedRemote.Load() != 1 || w.s.m.WaitReads.Load() != 0 || w.s.m.BytesRemote.Load() < 4096 || w.s.m.BytesLocal.Load() != 0 {
		t.Errorf("paused %d waits %d remote %d local %d", w.s.m.PausedRemote.Load(), w.s.m.WaitReads.Load(), w.s.m.BytesRemote.Load(), w.s.m.BytesLocal.Load())
	}

	// The pause file is looked at once a second, not per read: gone but cached, still paused.
	os.Remove(pause)
	if !w.s.runnerPaused() {
		t.Error("the pause check was not cached")
	}
	// Once the cache is old, the read waits on the fill again (a fill file exists, so the
	// stall rule ends the wait).
	w.s.pauseMu.Lock()
	w.s.pauseChk = time.Time{}
	w.s.pauseMu.Unlock()
	w.promoteChunk(t, w.m.HeadLen)
	w.s.cfg.FillStall = 300 * time.Millisecond
	waits := w.s.m.WaitReads.Load()
	off2 := off + 2*w.m.ChunkSize
	if _, errno := w.readAs(ctxPid(streamPid), h, off2, 4096); errno != 0 {
		t.Fatal(errno)
	}
	if w.s.m.WaitReads.Load() != waits+1 || w.s.m.PausedRemote.Load() != 1 || w.s.m.FillStalls.Load() != 1 {
		t.Errorf("waits %d -> %d paused %d stalls %d", waits, w.s.m.WaitReads.Load(), w.s.m.PausedRemote.Load(), w.s.m.FillStalls.Load())
	}
	// The promote lists a chunk again: reads come from the stub.
	w.promoteChunk(t, off2+w.m.ChunkSize)
	local := w.s.m.BytesLocal.Load()
	if _, errno := w.readAs(ctxPid(streamPid), h, off2+w.m.ChunkSize, 4096); errno != 0 || w.s.m.BytesLocal.Load() != local+4096 {
		t.Fatalf("read after the promote moved again: errno %v", errno)
	}
}

func TestWaitRunnerPausedReadsGoBackToStub(t *testing.T) {
	w := bgSetup(t)
	pause := filepath.Join(t.TempDir(), "runner.paused")
	if err := os.WriteFile(pause, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	w.s.cfg.RunnerPauseFile = pause
	h := w.open(t)
	off := w.m.HeadLen + 6*w.m.ChunkSize
	if _, errno := w.readAs(ctxPid(streamPid), h, off, 4096); errno != 0 {
		t.Fatal(errno)
	}
	w.promoteChunk(t, off+w.m.ChunkSize) // the runner resumed and listed a chunk
	local, remote := w.s.m.BytesLocal.Load(), w.s.m.BytesRemote.Load()
	b, errno := w.readAs(ctxPid(streamPid), h, off+w.m.ChunkSize, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off+w.m.ChunkSize:off+w.m.ChunkSize+4096]) {
		t.Fatalf("errno %v", errno)
	}
	if w.s.m.BytesLocal.Load() != local+4096 || w.s.m.BytesRemote.Load() != remote {
		t.Errorf("local %d -> %d remote %d -> %d", local, w.s.m.BytesLocal.Load(), remote, w.s.m.BytesRemote.Load())
	}
}

func TestWaitNoFillFileGoesToRemote(t *testing.T) {
	w := bgSetup(t)
	w.s.cfg.NoFill = 300 * time.Millisecond
	w.s.cfg.FillStall = 30 * time.Minute
	h := w.open(t)
	off := w.m.HeadLen + 7*w.m.ChunkSize
	start := time.Now()
	b, errno := w.readAs(ctxPid(streamPid), h, off+100, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off+100:off+100+4096]) {
		t.Fatalf("errno %v", errno)
	}
	if el := time.Since(start); el < 250*time.Millisecond || el > 5*time.Second {
		t.Errorf("took %v", el)
	}
	if got := w.wants(t); len(got) == 0 {
		t.Error("the want must still go out, for a runner that comes back")
	}
	if w.s.m.FillStalls.Load() != 1 || w.s.m.PausedRemote.Load() != 0 || w.s.m.BytesRemote.Load() < 4096 {
		t.Errorf("stalls %d paused %d remote %d", w.s.m.FillStalls.Load(), w.s.m.PausedRemote.Load(), w.s.m.BytesRemote.Load())
	}
	// Remembered: the next read does not wait again.
	waits := w.s.m.WaitReads.Load()
	off2 := off + 3*w.m.ChunkSize
	if _, errno := w.readAs(ctxPid(streamPid), h, off2, 4096); errno != 0 {
		t.Fatal(errno)
	}
	if w.s.m.WaitReads.Load() != waits || w.s.m.FillStalls.Load() != 1 {
		t.Errorf("second read waited again: waits %d -> %d", waits, w.s.m.WaitReads.Load())
	}
	// The promote starts and lists a chunk: reads come from the stub.
	w.promoteChunk(t, off2+w.m.ChunkSize)
	local := w.s.m.BytesLocal.Load()
	if _, errno := w.readAs(ctxPid(streamPid), h, off2+w.m.ChunkSize, 4096); errno != 0 || w.s.m.BytesLocal.Load() != local+4096 {
		t.Fatalf("read after the promote started: errno %v", errno)
	}
}

// With a fill file present the NOFILL time does not apply: a promote that moves is waited for.
func TestWaitFillFileProgressIgnoresNoFill(t *testing.T) {
	w := bgSetup(t)
	w.s.cfg.NoFill = 200 * time.Millisecond
	w.s.cfg.FillStall = 3 * time.Second
	w.promoteChunk(t, w.m.HeadLen) // the promote has started
	h := w.open(t)
	off := w.m.HeadLen + 5*w.m.ChunkSize
	done := make(chan syscall.Errno, 1)
	go func() { _, e := w.readAs(ctxPid(streamPid), h, off, 4096); done <- e }()
	for i := int64(1); i < 4; i++ { // well past NOFILL, a line every 150 ms
		time.Sleep(150 * time.Millisecond)
		w.promoteChunk(t, w.m.HeadLen+i*w.m.ChunkSize)
	}
	w.promoteChunk(t, off)
	if e := <-done; e != 0 {
		t.Fatal(e)
	}
	if w.rs.reqCount() != 0 || w.s.m.FillStalls.Load() != 0 || w.s.m.PausedRemote.Load() != 0 || w.s.m.BytesLocal.Load() < 4096 {
		t.Errorf("requests %d stalls %d paused %d local %d", w.rs.reqCount(), w.s.m.FillStalls.Load(), w.s.m.PausedRemote.Load(), w.s.m.BytesLocal.Load())
	}
}

// A fill file that exists but lists nothing new is the stall rule's, not NOFILL's.
func TestWaitFillFileStallsUnderStallRule(t *testing.T) {
	w := bgSetup(t)
	w.s.cfg.NoFill = 100 * time.Millisecond
	w.s.cfg.FillStall = 700 * time.Millisecond
	w.promoteChunk(t, w.m.HeadLen)
	h := w.open(t)
	off := w.m.HeadLen + 8*w.m.ChunkSize
	start := time.Now()
	b, errno := w.readAs(ctxPid(streamPid), h, off, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("errno %v", errno)
	}
	if el := time.Since(start); el < 600*time.Millisecond {
		t.Errorf("gave up after %v, before the stall time", el)
	}
	if w.s.m.FillStalls.Load() != 1 || w.s.m.PausedRemote.Load() != 0 {
		t.Errorf("stalls %d paused %d", w.s.m.FillStalls.Load(), w.s.m.PausedRemote.Load())
	}
}

func TestConfigRunnerPauseAndNoFillEnv(t *testing.T) {
	env := map[string]string{"TIERFS_MOUNT": "/m", "TIERFS_MANIFESTS": "/f", "TIERFS_STUB_ROOTS": "/s", "TIERFS_REMOTE_BASE": "http://x"}
	get := func(k string) string { return env[k] }
	c, err := ConfigFromEnv(get)
	if err != nil || c.RunnerPauseFile != "" || c.NoFill != 0 {
		t.Fatalf("default: %+v %v", c, err)
	}
	env["TIERFS_RUNNER_PAUSE_FILE"] = "/state/runner.paused"
	env["TIERFS_NOFILL_S"] = "5"
	if c, err = ConfigFromEnv(get); err != nil || c.RunnerPauseFile != "/state/runner.paused" || c.NoFill != 5*time.Second {
		t.Fatalf("set: %+v %v", c, err)
	}
	env["TIERFS_NOFILL_S"] = "0"
	if _, err = ConfigFromEnv(get); err == nil {
		t.Fatal("a zero NOFILL must be an error")
	}
}

func TestConfigDefaultStallAndNoFill(t *testing.T) {
	w := wSetup(t)
	if w.s.cfg.FillStall != 10*time.Second || w.s.cfg.NoFill != 3*time.Second {
		t.Errorf("FillStall %v NoFill %v", w.s.cfg.FillStall, w.s.cfg.NoFill)
	}
}
