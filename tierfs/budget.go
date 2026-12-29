package tierfs

import (
	"encoding/json"
	"errors"
	"log"
	"math"
	"os"
	"sync"
	"time"
)

// DefaultBgBytesPerDay is the most remote bytes the background and unlisted
// readers may fetch from the provider in one UTC day (TIERFS_BG_BYTES_PER_DAY).
// No cap: Plex's analysis of an offloaded file must work as on a local one. Set
// TIERFS_BG_BYTES_PER_DAY only for a provider that limits downloads.
const DefaultBgBytesPerDay int64 = math.MaxInt64

// DefaultBgBudgetFile is the file name of the persisted counter, inside the
// manifests folder unless TIERFS_BG_BUDGET_FILE says otherwise. The manifest
// scan skips this name.
const DefaultBgBudgetFile = "bg_budget.json"

var errBgBudget = errors.New("background remote byte budget spent")

// budgetState is the file's content. day is the UTC date the count is for;
// another reader (the alerts wiring) treats a file of an earlier day as zero.
type budgetState struct {
	Day        string `json:"day"`
	SpentBytes int64  `json:"spent_bytes"`
	LimitBytes int64  `json:"limit_bytes"`
}

// byteBudget counts the bytes fetched from the remote on behalf of readers
// that are not watching (readerBackground, readerDeep, readerOther), per UTC day. It is
// written to a file after every charge and read back at start, so a restart or
// a crash loop does not hand out a fresh budget. A player or a Plex stream is
// never charged or refused.
type byteBudget struct {
	mu     sync.Mutex
	limit  int64 // <= 0: nothing may be read
	now    func() time.Time
	path   string // "": memory only
	day    string
	spent  int64
	warned bool
}

func newByteBudget(limit int64) *byteBudget {
	return &byteBudget{limit: limit, now: time.Now}
}

// newPersistentBudget is newByteBudget backed by the file at path. A file of an
// earlier day starts a new day; a file that exists but cannot be read counts as
// a spent day (never as an unlimited one, unless no cap is set), and is rewritten.
func newPersistentBudget(limit int64, path string) *byteBudget {
	b := newByteBudget(limit)
	b.path = path
	if path == "" {
		return b
	}
	raw, err := os.ReadFile(path)
	switch {
	case errors.Is(err, os.ErrNotExist):
	case err != nil:
		b.badFileLocked("unreadable (" + err.Error() + ")")
	default:
		var st budgetState
		if err := json.Unmarshal(raw, &st); err != nil || st.Day == "" || st.SpentBytes < 0 {
			b.badFileLocked("is not valid")
		} else if st.Day == b.today() {
			b.day, b.spent = st.Day, st.SpentBytes
		}
	}
	return b
}

// badFileLocked starts the day from a state file that cannot be used: as spent, so a crash
// loop hands out no fresh budget. With no cap there is no budget to guard, and a file a host
// crash cut short must not refuse the scanner and the analysis for the rest of the day.
func (b *byteBudget) badFileLocked(why string) {
	b.rollLocked()
	if b.limit == DefaultBgBytesPerDay {
		log.Printf("background budget file %s: no cap is set, today's count starts at zero", why)
	} else {
		log.Printf("background budget file %s: treating today's budget as spent", why)
		b.spent = max(b.limit, 1)
	}
	b.persistLocked()
}

func (b *byteBudget) today() string { return b.now().UTC().Format("2006-01-02") }

// rollLocked starts a new day's count when the date changed. b.mu must be held.
func (b *byteBudget) rollLocked() {
	if d := b.today(); d != b.day {
		b.day, b.spent = d, 0
	}
}

// persistLocked writes the state file (temp file, then rename). A failure is
// logged once; the count in memory still holds for this process.
func (b *byteBudget) persistLocked() {
	if b.path == "" {
		return
	}
	raw, _ := json.Marshal(budgetState{Day: b.day, SpentBytes: b.spent, LimitBytes: max(b.limit, 0)})
	tmp := b.path + ".tmp"
	err := os.WriteFile(tmp, raw, 0o644)
	if err == nil {
		err = os.Rename(tmp, b.path)
	}
	if err != nil && !b.warned {
		b.warned = true
		log.Printf("background budget file not written: %v", err)
	}
}

// Used is the bytes charged today.
func (b *byteBudget) Used() int64 {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.rollLocked()
	return b.spent
}

// Left is how many bytes may still be charged today (never negative).
func (b *byteBudget) Left() int64 {
	if b.limit <= 0 {
		return 0
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	b.rollLocked()
	return max(b.limit-b.spent, 0)
}

// Allow reports whether a read may start: some budget is left.
func (b *byteBudget) Allow() bool { return b.Left() > 0 }

// Charge adds n bytes that were just fetched, and writes the state file.
func (b *byteBudget) Charge(n int64) {
	if n <= 0 {
		return
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	b.rollLocked()
	b.spent += n
	b.persistLocked()
}
