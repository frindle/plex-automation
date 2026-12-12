package tierfs

import (
	"bytes"
	"strings"
	"testing"
	"time"
)

func TestWaitHistogram(t *testing.T) {
	m := &Metrics{}
	m.ObserveWait(200 * time.Millisecond)
	m.ObserveWait(4 * time.Second)
	m.ObserveWait(2 * time.Minute)
	m.ObserveTTFB(30 * time.Millisecond)
	var b bytes.Buffer
	m.WriteProm(&b)
	out := b.String()
	for _, want := range []string{
		`tierfs_wait_seconds_bucket{le="0.1"} 0`,
		`tierfs_wait_seconds_bucket{le="0.5"} 1`,
		`tierfs_wait_seconds_bucket{le="5"} 2`,
		`tierfs_wait_seconds_bucket{le="60"} 2`,
		`tierfs_wait_seconds_bucket{le="+Inf"} 3`,
		"tierfs_wait_seconds_count 3",
		"tierfs_wait_seconds_sum 124.2",
		`tierfs_remote_ttfb_seconds_bucket{le="0.05"} 1`,
		"tierfs_remote_ttfb_seconds_count 1",
	} {
		if !strings.Contains(out, want+"\n") {
			t.Errorf("missing %q in:\n%s", want, out)
		}
	}
}
