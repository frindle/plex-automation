package tierfs

import (
	"encoding/json"
	"os"
)

// testDeadPath is the runner's TEST_DEAD_FILE: {"<row id>": [[lo, hi], ...]}, byte ranges of the
// remote file a live test treats as gone from Usenet. The runner's promote reads them as zeros;
// tierfs zero-fills them in what the remote sends too, as AltMount does for articles that are
// gone, so a player that falls back to the remote meets the loss as well. No file or no entry:
// nothing changes (the normal case). "<row id>:own" lists ranges gone from the row's own upload alone,
// the one tierfs reads: only the promote has its twins.
func testDeadPath() string {
	if p := os.Getenv("TIERING_TEST_DEAD_FILE"); p != "" {
		return p
	}
	return "/state/test-dead.json"
}

// deadSpans is the file's ranges for id; nil when the file is missing or unreadable.
func deadSpans(path, id string) [][2]int64 {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var all map[string][][2]int64
	if json.Unmarshal(b, &all) != nil {
		return nil
	}
	var out [][2]int64
	for _, s := range append(all[id], all[id+":own"]...) {
		if s[1] > s[0] && s[0] >= 0 {
			out = append(out, s)
		}
	}
	return out
}

// zeroDead zero-fills the bytes of p, which starts at remote offset off, that fall in spans.
func zeroDead(spans [][2]int64, off int64, p []byte) {
	for _, s := range spans {
		if lo, hi := max(s[0], off), min(s[1], off+int64(len(p))); lo < hi {
			clear(p[lo-off : hi-off])
		}
	}
}
