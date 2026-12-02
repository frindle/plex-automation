package tierfs

import (
	"errors"
	"sync"
	"time"
)

// DefaultBgBytesPerDay is the most remote bytes the background and unlisted
// readers may pull in a rolling 24 hours (TIERFS_BG_BYTES_PER_DAY). A whole-file
// analysis of a remux is tens of GiB, so a library-wide Analyze would otherwise
// move terabytes from the provider.
const DefaultBgBytesPerDay int64 = 100 << 30

const (
	budgetWindow  = 24 * time.Hour
	budgetBuckets = 48 // half-hour buckets
)

var errBgBudget = errors.New("background remote byte budget spent")

// byteBudget is a rolling-window byte counter. Only the readers that are not
// watching (readerBackground, readerOther) are charged; a player or a Plex
// stream is never refused.
type byteBudget struct {
	mu     sync.Mutex
	limit  int64 // <= 0: nothing may be read
	now    func() time.Time
	bucket [budgetBuckets]int64
	stamp  [budgetBuckets]int64 // bucket number each slot holds
}

func newByteBudget(limit int64) *byteBudget {
	return &byteBudget{limit: limit, now: time.Now}
}

func (b *byteBudget) slot() (int, int64) {
	n := b.now().UnixNano() / int64(budgetWindow/budgetBuckets)
	return int(n % budgetBuckets), n
}

// usedLocked sums the buckets still inside the window. b.mu must be held.
func (b *byteBudget) usedLocked() int64 {
	_, cur := b.slot()
	var sum int64
	for i := range b.bucket {
		if b.stamp[i] > cur-budgetBuckets && b.stamp[i] <= cur {
			sum += b.bucket[i]
		}
	}
	return sum
}

// Used is the bytes charged in the last 24 hours.
func (b *byteBudget) Used() int64 {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.usedLocked()
}

// Left is how many bytes may still be charged (never negative).
func (b *byteBudget) Left() int64 {
	if b.limit <= 0 {
		return 0
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if l := b.limit - b.usedLocked(); l > 0 {
		return l
	}
	return 0
}

// Allow reports whether a read may start: some budget is left.
func (b *byteBudget) Allow() bool { return b.Left() > 0 }

// Charge adds n bytes that were just read.
func (b *byteBudget) Charge(n int64) {
	if n <= 0 {
		return
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	i, cur := b.slot()
	if b.stamp[i] != cur {
		b.stamp[i], b.bucket[i] = cur, 0
	}
	b.bucket[i] += n
}
