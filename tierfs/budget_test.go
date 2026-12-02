package tierfs

import (
	"syscall"
	"testing"
	"time"
)

func TestByteBudgetRollingWindow(t *testing.T) {
	now := time.Unix(1_800_000_000, 0)
	b := newByteBudget(100)
	b.now = func() time.Time { return now }
	if !b.Allow() || b.Left() != 100 {
		t.Fatal("fresh budget")
	}
	b.Charge(60)
	now = now.Add(12 * time.Hour)
	b.Charge(40)
	if b.Allow() || b.Used() != 100 || b.Left() != 0 {
		t.Fatalf("spent: used %d left %d", b.Used(), b.Left())
	}
	now = now.Add(12*time.Hour + time.Hour) // the first 60 are older than a day
	if !b.Allow() || b.Used() != 40 || b.Left() != 60 {
		t.Fatalf("after the window: used %d left %d", b.Used(), b.Left())
	}
	now = now.Add(48 * time.Hour)
	if b.Used() != 0 {
		t.Fatalf("everything expired, used %d", b.Used())
	}
	if newByteBudget(-1).Allow() || newByteBudget(0).Allow() {
		t.Fatal("a zero or negative limit allows nothing")
	}
}

func TestConfigBgBudgetEnv(t *testing.T) {
	env := map[string]string{"TIERFS_MOUNT": "/m", "TIERFS_MANIFESTS": "/f", "TIERFS_STUB_ROOTS": "/s", "TIERFS_REMOTE_BASE": "http://x"}
	get := func(k string) string { return env[k] }
	c, err := ConfigFromEnv(get)
	if err != nil || c.BgBytesPerDay != 0 {
		t.Fatalf("default: %v %v", c.BgBytesPerDay, err)
	}
	env["TIERFS_BG_BYTES_PER_DAY"] = "50GiB"
	if c, err = ConfigFromEnv(get); err != nil || c.BgBytesPerDay != 50<<30 {
		t.Fatalf("50GiB: %v %v", c.BgBytesPerDay, err)
	}
	env["TIERFS_BG_BYTES_PER_DAY"] = "0"
	if c, err = ConfigFromEnv(get); err != nil || c.BgBytesPerDay >= 0 {
		t.Fatalf("0 must mean no background remote reads: %v %v", c.BgBytesPerDay, err)
	}
	env["TIERFS_BG_BYTES_PER_DAY"] = "lots"
	if _, err = ConfigFromEnv(get); err == nil {
		t.Fatal("a bad size must be an error")
	}
}

// The scanner, analysis jobs and unlisted readers share a daily remote byte
// budget. Once it is spent their middle reads fail at once and touch nothing
// on the remote; a Plex stream is never refused.
func TestBackgroundReadsStopWhenBudgetSpent(t *testing.T) {
	w := wSetup(t)
	w.s.bgBudget = newByteBudget(1 << 20)
	w.s.cfg.WaitTimeout = 200 * time.Millisecond
	mid := w.m.HeadLen + 3*w.m.ChunkSize
	for _, pid := range []uint32{scanPid, otherPid} {
		h := w.open(t)
		if _, errno := w.readAs(ctxPid(pid), h, mid, 1<<19); errno != 0 {
			t.Fatalf("pid %d: read inside the budget: errno %v", pid, errno)
		}
		if _, errno := w.readAs(ctxPid(pid), h, mid, 1<<19); errno != 0 {
			t.Fatalf("pid %d: second read: errno %v", pid, errno)
		}
		reqs := w.rs.reqCount()
		start := time.Now()
		if _, errno := w.readAs(ctxPid(pid), h, mid+w.m.ChunkSize, 4096); errno != syscall.EIO {
			t.Fatalf("pid %d: read past the budget: errno %v, want EIO", pid, errno)
		}
		if time.Since(start) > time.Second {
			t.Errorf("pid %d: refusal was not quick", pid)
		}
		if w.rs.reqCount() != reqs {
			t.Errorf("pid %d: a refused read used the remote", pid)
		}
		w.s.bgBudget = newByteBudget(1 << 20) // fresh budget for the next reader class
	}
	w.s.bgBudget = newByteBudget(1 << 20)
	w.s.bgBudget.Charge(1 << 20)
	if w.s.m.BgRefused.Load() < 2 {
		t.Errorf("refused counter = %d", w.s.m.BgRefused.Load())
	}
	// A head read is local and still works with the budget spent.
	h := w.open(t)
	if _, errno := w.readAs(ctxPid(scanPid), h, 0, 4096); errno != 0 {
		t.Fatalf("head read with the budget spent: errno %v", errno)
	}
	// A Plex stream waits for the promote as usual and is not refused.
	w.promoteChunk(t, mid)
	if b, errno := w.readAs(ctxPid(streamPid), h, mid, 4096); errno != 0 || len(b) != 4096 {
		t.Fatalf("stream read with the budget spent: errno %v", errno)
	}
}

func TestBackgroundBytesAreCountedPerClass(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	mid := w.m.HeadLen + 2*w.m.ChunkSize
	if _, errno := w.readAs(ctxPid(scanPid), h, mid, 8192); errno != 0 {
		t.Fatal(errno)
	}
	if _, errno := w.readAs(ctxPid(otherPid), h, mid, 4096); errno != 0 {
		t.Fatal(errno)
	}
	if w.s.m.BytesBg.Load() != 8192 || w.s.m.BytesOther.Load() != 4096 {
		t.Fatalf("bg %d other %d", w.s.m.BytesBg.Load(), w.s.m.BytesOther.Load())
	}
	if w.s.bgBudget.Used() != 8192+4096 {
		t.Fatalf("budget used %d", w.s.bgBudget.Used())
	}
}
