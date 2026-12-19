package tierfs

import (
	"fmt"
	"io"
	"sync/atomic"
	"time"
)

var ttfbBuckets = []float64{0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10}
var waitBuckets = []float64{0.1, 0.5, 1, 2, 5, 10, 30, 60}

// hist is a Prometheus histogram of durations, safe for concurrent use. Its bucket bounds
// (at most 8) are passed to observe and write, so a zero Metrics works.
type hist struct {
	count  atomic.Int64
	sumNS  atomic.Int64
	counts [9]atomic.Int64 // non-cumulative, last is +Inf
}

func (h *hist) observe(bounds []float64, d time.Duration) {
	h.count.Add(1)
	h.sumNS.Add(int64(d))
	s := d.Seconds()
	for i, b := range bounds {
		if s <= b {
			h.counts[i].Add(1)
			return
		}
	}
	h.counts[len(bounds)].Add(1)
}

func (h *hist) write(w io.Writer, bounds []float64, name, help string) {
	fmt.Fprintf(w, "# HELP %s %s\n# TYPE %s histogram\n", name, help, name)
	var cum int64
	for i, b := range bounds {
		cum += h.counts[i].Load()
		fmt.Fprintf(w, "%s_bucket{le=\"%g\"} %d\n", name, b, cum)
	}
	cum += h.counts[len(bounds)].Load()
	fmt.Fprintf(w, "%s_bucket{le=\"+Inf\"} %d\n", name, cum)
	fmt.Fprintf(w, "%s_sum %g\n%s_count %d\n", name, float64(h.sumNS.Load())/1e9, name, h.count.Load())
}

// Metrics holds the process-wide counters, exposed on /metrics.
type Metrics struct {
	BytesLocal      atomic.Int64
	BytesRemote     atomic.Int64
	OpenHandles     atomic.Int64
	ActiveStreams   atomic.Int64
	RemoteErrors    atomic.Int64
	RemoteReqs      atomic.Int64
	Manifests       atomic.Int64
	BadChunks       atomic.Int64
	SlotTimeouts    atomic.Int64
	WaitingReads    atomic.Int64
	WaitReads       atomic.Int64
	WaitTimeouts    atomic.Int64
	WaitFailed      atomic.Int64
	WantEvents      atomic.Int64
	BytesBg         atomic.Int64 // remote bytes served to background readers (scanner, analysis)
	BytesOther      atomic.Int64 // remote bytes served to unlisted readers
	BgRefused       atomic.Int64 // background or unlisted reads refused: budget spent
	FillStalls      atomic.Int64 // player reads served from the remote because the promote made no progress
	PausedRemote    atomic.Int64 // player reads sent to the remote at once because the runner is paused
	RemoteFirst     atomic.Int64 // player reads of an unlisted, unheld chunk served from the remote, not waited for
	PendingZeroRuns atomic.Int64 // chunks of a pending manifest served with a zero run after a second fetch
	// BgLeft reports the bytes of the daily background budget left. It is asked at every scrape.
	BgLeft func() int64

	ttfb hist // remote time to first byte
	wait hist // how long a player read waited for the promote
}

// ObserveWait records how long a player read waited for the promote (any outcome).
func (m *Metrics) ObserveWait(d time.Duration) { m.wait.observe(waitBuckets, d) }

// ObserveTTFB records the time from sending a remote request to its response
// headers.
func (m *Metrics) ObserveTTFB(d time.Duration) { m.ttfb.observe(ttfbBuckets, d) }

func (m *Metrics) bgLeft() int64 {
	if m.BgLeft == nil {
		return 0
	}
	return m.BgLeft()
}

// WriteProm writes the metrics in Prometheus text format.
func (m *Metrics) WriteProm(w io.Writer) {
	g := func(name, typ, help string, v int64) {
		fmt.Fprintf(w, "# HELP %s %s\n# TYPE %s %s\n%s %d\n", name, help, name, typ, name, v)
	}
	g("tierfs_bytes_local_total", "counter", "Bytes served from the local stub.", m.BytesLocal.Load())
	g("tierfs_bytes_remote_total", "counter", "Bytes served from the remote.", m.BytesRemote.Load())
	g("tierfs_open_handles", "gauge", "Open file handles.", m.OpenHandles.Load())
	g("tierfs_active_streams", "gauge", "Remote streams holding a slot.", m.ActiveStreams.Load())
	g("tierfs_remote_errors_total", "counter", "Failed remote requests and body reads.", m.RemoteErrors.Load())
	g("tierfs_remote_requests_total", "counter", "Remote HTTP requests started.", m.RemoteReqs.Load())
	g("tierfs_bad_chunks_total", "counter", "Remote chunks that failed verification.", m.BadChunks.Load())
	g("tierfs_slot_timeouts_total", "counter", "Reads that gave up waiting for a free stream slot.", m.SlotTimeouts.Load())
	g("tierfs_waiting_reads", "gauge", "Player reads waiting for the promote.", m.WaitingReads.Load())
	g("tierfs_wait_reads_total", "counter", "Player reads that had to wait for the promote.", m.WaitReads.Load())
	g("tierfs_wait_timeouts_total", "counter", "Player reads that gave up with no progress in the fill file.", m.WaitTimeouts.Load())
	g("tierfs_wait_failed_total", "counter", "Player reads failed by a failed line in the fill file.", m.WaitFailed.Load())
	g("tierfs_want_events_total", "counter", "Want events written.", m.WantEvents.Load())
	g("tierfs_bytes_remote_background_total", "counter", "Remote bytes served to background readers (scanner, analysis jobs).", m.BytesBg.Load())
	g("tierfs_bytes_remote_other_total", "counter", "Remote bytes served to readers that are not listed anywhere.", m.BytesOther.Load())
	g("tierfs_bg_budget_refused_total", "counter", "Background or unlisted reads refused because the daily remote byte budget was spent.", m.BgRefused.Load())
	g("tierfs_bg_budget_left_bytes", "gauge", "Remote bytes the background and unlisted readers may still read today.", m.bgLeft())
	g("tierfs_paused_remote_reads_total", "counter", "Player reads served from the remote at once because the runner is paused.", m.PausedRemote.Load())
	g("tierfs_remote_first_reads_total", "counter", "Player reads of a chunk the promote had not listed, served from the verified remote instead of waiting.", m.RemoteFirst.Load())
	g("tierfs_fill_stalls_total", "counter", "Player reads served from the remote because the promote made no progress.", m.FillStalls.Load())
	g("tierfs_pending_zero_runs_total", "counter", "Chunks of a pending manifest served with a zero run after a second fetch.", m.PendingZeroRuns.Load())
	g("tierfs_manifests", "gauge", "Valid manifests currently loaded.", m.Manifests.Load())
	m.ttfb.write(w, ttfbBuckets, "tierfs_remote_ttfb_seconds", "Time to first byte (response headers) of remote requests.")
	m.wait.write(w, waitBuckets, "tierfs_wait_seconds", "How long player reads waited for the promote, whatever the outcome.")
}
