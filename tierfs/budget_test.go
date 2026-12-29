package tierfs

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestByteBudgetDayAndPersistence(t *testing.T) {
	// Late in today (UTC): the persisted file is read with the real clock, so the day must be today.
	now := time.Now().UTC().Truncate(24 * time.Hour).Add(23 * time.Hour)
	path := filepath.Join(t.TempDir(), "bg_budget.json")
	b := newPersistentBudget(100, path)
	b.now = func() time.Time { return now }
	if !b.Allow() || b.Left() != 100 {
		t.Fatal("fresh budget")
	}
	b.Charge(60)
	// The file is written after every charge, with the keys the alerts reader looks for.
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var st map[string]any
	if err := json.Unmarshal(raw, &st); err != nil || st["day"] != now.Format("2006-01-02") || st["spent_bytes"] != float64(60) || st["limit_bytes"] != float64(100) {
		t.Fatalf("state file = %s (%v)", raw, err)
	}
	// A restart (same file, same day) keeps the spent bytes: a crash loop is not a fresh budget.
	b2 := newPersistentBudget(100, path)
	b2.now = func() time.Time { return now }
	if b2.Used() != 60 || b2.Left() != 40 {
		t.Fatalf("after restart: used %d left %d", b2.Used(), b2.Left())
	}
	b2.Charge(40)
	if b2.Allow() || b2.Left() != 0 {
		t.Fatal("spent")
	}
	// The next UTC day starts again from zero.
	now = now.Add(2 * time.Hour)
	if !b2.Allow() || b2.Used() != 0 || b2.Left() != 100 {
		t.Fatalf("next day: used %d left %d", b2.Used(), b2.Left())
	}
	if newByteBudget(-1).Allow() || newByteBudget(0).Allow() {
		t.Fatal("a zero or negative limit allows nothing")
	}
	// A file of an earlier day is not counted.
	os.WriteFile(path, []byte(`{"day":"2020-01-01","spent_bytes":999,"limit_bytes":100}`), 0o644)
	if b3 := newPersistentBudget(100, path); b3.Used() != 0 {
		t.Fatalf("old day counted: %d", b3.Used())
	}
}

// A state file that cannot be understood must not hand out a fresh budget.
func TestByteBudgetCorruptFileCountsAsSpent(t *testing.T) {
	path := filepath.Join(t.TempDir(), "bg_budget.json")
	os.WriteFile(path, []byte("{not json"), 0o644)
	b := newPersistentBudget(100, path)
	if b.Allow() {
		t.Fatal("a corrupt state file allowed reads")
	}
}

// With no cap (the default) there is no budget to guard: a state file a host crash left empty
// must not refuse the scanner and the analysis until the next day.
func TestByteBudgetCorruptFileWithNoCapRefusesNothing(t *testing.T) {
	path := filepath.Join(t.TempDir(), "bg_budget.json")
	os.WriteFile(path, nil, 0o644)
	b := newPersistentBudget(DefaultBgBytesPerDay, path)
	if !b.Allow() {
		t.Fatal("an empty state file refused reads although no cap is set")
	}
	if b.Used() != 0 {
		t.Fatalf("the day starts with %d spent", b.Used())
	}
}

// The restart case end to end: a server built on the same file starts with what the last one spent.
func TestBgBudgetSurvivesServerRestart(t *testing.T) {
	w := wSetup(t)
	w.s.bgBudget = newPersistentBudget(1<<30, filepath.Join(w.mdir, DefaultBgBudgetFile))
	w.s.bgBudget.Charge(123456)
	s2, err := New(Config{Mount: "/unused", Manifests: w.mdir, StubRoots: []string{w.stubs}, Remote: RemoteConfig{Base: w.rs.URL}, BgBytesPerDay: 1 << 30})
	if err != nil {
		t.Fatal(err)
	}
	if s2.bgBudget.Used() != 123456 {
		t.Fatalf("restarted server starts with %d spent", s2.bgBudget.Used())
	}
	// The state file sits in the manifests folder and is not a manifest.
	s2.Reload()
	if len(s2.badSeen) != 0 {
		t.Fatalf("the budget file was taken for a manifest: %v", s2.badSeen)
	}
}

// tierfs_bg_budget_left_bytes is computed at scrape time: it comes back when the day turns.
func TestBgBudgetLeftMetricIsLive(t *testing.T) {
	now := time.Date(2026, 12, 3, 12, 0, 0, 0, time.UTC)
	b := newByteBudget(100)
	b.now = func() time.Time { return now }
	m := &Metrics{BgLeft: b.Left}
	b.Charge(100)
	var out bytes.Buffer
	m.WriteProm(&out)
	if !strings.Contains(out.String(), "tierfs_bg_budget_left_bytes 0\n") {
		t.Fatalf("spent: %s", out.String())
	}
	now = now.Add(24 * time.Hour)
	out.Reset()
	m.WriteProm(&out)
	if !strings.Contains(out.String(), "tierfs_bg_budget_left_bytes 100\n") {
		t.Fatalf("next day, no read in between: %s", out.String())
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
		w.s.bgBudget = newByteBudget(1 << 30)
		h := w.open(t)
		if _, errno := w.readAs(ctxPid(pid), h, mid, 1<<19); errno != 0 {
			t.Fatalf("pid %d: read inside the budget: errno %v", pid, errno)
		}
		w.s.bgBudget.Charge(1 << 30) // the rest of the day's budget goes
		h = w.open(t)                // the next file: only a reader already in one goes on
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
	// The budget is charged with what the remote sent: at least the verified chunk behind the 8 KiB.
	if used := w.s.bgBudget.Used(); used < w.m.ChunkSize {
		t.Fatalf("budget used %d, less than one fetched chunk", used)
	}
}
