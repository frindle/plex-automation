package tierfs

import (
	"context"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/hanwen/go-fuse/v2/fuse"
)

const (
	commMax       = 15 // /proc/<pid>/comm is cut to 15 characters
	classTTL      = 30 * time.Second
	classCacheMax = 4096
)

// DefaultBackgroundComms names the readers that keep the remote stream.
// "watch-align" is the webhook's ffmpeg matching the sound of an old and a new copy before an upgrade:
// a few short windows, which must not promote the file.
var DefaultBackgroundComms = []string{"Plex Media Scan", "watch-align"}

// DefaultStreamComms names Plex's own streaming processes. A read by one of them is someone pressing
// play (or a sync), so it asks for the file on its first read. The server itself asks like a listed
// player, near the end of the head: opening an item's page makes it read the header with nobody watching.
var DefaultStreamComms = []string{"Plex Media Server", "Plex Transcoder", "Plex DLNA Server"}

// DefaultPlayerComms names the other readers that wait for a promote. It is empty: a reader that is not
// listed anywhere (a backup or checksum job, a subtitle sync, another media server, an arr's ffprobe)
// must never start a promote or hang for it, so it reads the middle from the remote. An operator who
// plays through another program lists its comm here (TIERFS_PLAYER_COMMS).
var DefaultPlayerComms []string

// readerKind is what a reader is to tierfs.
type readerKind uint8

const (
	readerPlayer     readerKind = iota // a listed player: waits for the middle; asks for it near the end of the head, a quarter into a short one
	readerStream                       // a Plex stream: waits for the middle; asks for it on its first read
	readerServer                       // the Plex server itself: a stream, but it also reads the header when someone only opens the item's page, so it asks like a player
	readerBackground                   // the scanner and analysis jobs: reads the middle from the remote
	readerOther                        // an unlisted or unreadable reader: handled like background, never asks for a promote
	readerDeep                         // Plex's deep check (--analyze-deeply): background, but it saves where a read failed as the file's length
	readerAlign                        // the live switch's audio match: reads the remote like background, but is never charged or refused
)

// background reports whether a reader of this kind reads the middle from the remote and never asks for a promote.
func (k readerKind) background() bool {
	return k == readerBackground || k == readerDeep || k == readerOther || k == readerAlign
}

// alignComms names the readers that make the short, user-facing reads of the live
// switch. They read the middle from the remote and never promote, but the daily byte
// budget does not apply to them: a budget spent by a backup must not break a switch
// someone is watching.
var alignComms = []string{"watch-align", "swapproof-read"} // the second is the swap proof's ffmpeg (tiering/Dockerfile links it)

type classEntry struct {
	kind readerKind
	at   time.Time
}

// classifier tells background readers (the Plex scanner and Plex's analysis
// transcodes) from players, using the caller's pid from the FUSE request. Only
// a reader named as a stream or a player waits for and asks for a promote; a
// pid it cannot read, or a name it does not know, is read from the remote.
type classifier struct {
	procRoot string
	names    map[string]struct{}
	streams  map[string]struct{}
	players  map[string]struct{}
	align    map[string]struct{}

	mu    sync.Mutex
	cache map[uint32]classEntry
}

func newClassifier(procRoot string, comms []string) *classifier {
	if procRoot == "" {
		procRoot = "/proc"
	}
	c := &classifier{procRoot: procRoot, names: commSet(comms), cache: map[uint32]classEntry{}}
	c.streams = commSet(DefaultStreamComms)
	c.players = commSet(DefaultPlayerComms)
	c.align = commSet(alignComms)
	return c
}

// withPlayers sets the names of the non-Plex players that wait for a promote.
func (c *classifier) withPlayers(comms []string) *classifier {
	c.players = commSet(comms)
	return c
}

// withStreams replaces the streaming process names (nil keeps the default).
func (c *classifier) withStreams(comms []string) *classifier {
	if comms != nil {
		c.streams = commSet(comms)
	}
	return c
}

func commSet(comms []string) map[string]struct{} {
	set := map[string]struct{}{}
	for _, n := range comms {
		if n = strings.TrimSpace(n); n != "" {
			set[truncComm(n)] = struct{}{}
		}
	}
	return set
}

func truncComm(s string) string {
	if len(s) > commMax {
		return s[:commMax]
	}
	return s
}

// background reports whether the request in ctx comes from a reader that reads the middle from the
// remote: the scanner and analysis jobs, and every reader that is not listed (or cannot be read).
func (c *classifier) background(ctx context.Context) bool {
	k := c.kind(ctx)
	return k.background()
}

// kind classifies the caller of the request in ctx. A request that carries no caller, or a server
// with no names at all, is a player (nothing to tell readers apart by); a caller it cannot read or
// does not know is readerOther.
func (c *classifier) kind(ctx context.Context) readerKind {
	caller, ok := fuse.FromContext(ctx)
	if !ok || len(c.names)+len(c.streams)+len(c.players) == 0 {
		return readerPlayer // no caller at all (not a FUSE request), or nothing to tell readers apart by
	}
	if caller.Pid == 0 {
		return readerOther // a request from another pid namespace (no pid: host): who it is is unknown
	}
	pid := caller.Pid
	now := time.Now()
	c.mu.Lock()
	if e, ok := c.cache[pid]; ok && now.Sub(e.at) < classTTL {
		c.mu.Unlock()
		return e.kind
	}
	c.mu.Unlock()
	k := c.classify(pid)
	c.mu.Lock()
	if len(c.cache) >= classCacheMax {
		c.cache = map[uint32]classEntry{}
	}
	c.cache[pid] = classEntry{k, now}
	c.mu.Unlock()
	return k
}

func (c *classifier) comm(pid uint32) (string, bool) {
	b, err := os.ReadFile(filepath.Join(c.procRoot, strconv.FormatUint(uint64(pid), 10), "comm"))
	if err != nil {
		return "", false
	}
	return strings.TrimRight(string(b), "\n"), true
}

func (c *classifier) ppid(pid uint32) (uint32, bool) {
	b, err := os.ReadFile(filepath.Join(c.procRoot, strconv.FormatUint(uint64(pid), 10), "stat"))
	if err != nil {
		return 0, false
	}
	s := string(b)
	i := strings.LastIndexByte(s, ')') // comm may hold spaces and parens
	if i < 0 {
		return 0, false
	}
	f := strings.Fields(s[i+1:]) // state ppid ...
	if len(f) < 2 {
		return 0, false
	}
	n, err := strconv.ParseUint(f[1], 10, 32)
	return uint32(n), err == nil && n > 0
}

// tgid maps a thread id (what the FUSE request carries) to its process id.
func (c *classifier) tgid(tid uint32) (uint32, bool) {
	b, err := os.ReadFile(filepath.Join(c.procRoot, strconv.FormatUint(uint64(tid), 10), "status"))
	if err != nil {
		return 0, false
	}
	for _, ln := range strings.Split(string(b), "\n") {
		if v, ok := strings.CutPrefix(ln, "Tgid:"); ok {
			n, err := strconv.ParseUint(strings.TrimSpace(v), 10, 32)
			return uint32(n), err == nil && n > 0
		}
	}
	return 0, false
}

// classify looks at the comm of the caller's process (the thread group
// leader, so a renamed worker thread does not matter) and of its parent.
func (c *classifier) classify(tid uint32) readerKind {
	pid, ok := c.tgid(tid)
	if !ok {
		return readerOther // cannot resolve it: not a reader that may promote
	}
	name, ok := c.comm(pid)
	if !ok {
		return readerOther // cannot read it: not a reader that may promote
	}
	if _, al := c.align[truncComm(name)]; al {
		return readerAlign
	}
	if _, bg := c.names[truncComm(name)]; bg {
		if args, ok := c.cmdline(pid); ok && slices.Contains(args, "--analyze-deeply") {
			return readerDeep
		}
		return readerBackground
	}
	if pp, ok := c.ppid(pid); ok {
		if pn, ok := c.comm(pp); ok {
			if _, al := c.align[truncComm(pn)]; al {
				return readerAlign
			}
			if _, bg := c.names[truncComm(pn)]; bg {
				return readerBackground
			}
		}
	}
	if name == transcoderComm {
		if args, ok := c.cmdline(pid); ok && analysisJob(args) {
			return readerBackground
		}
	}
	if _, st := c.streams[truncComm(name)]; st {
		if truncComm(name) == truncComm(serverComm) {
			return readerServer
		}
		return readerStream
	}
	if _, pl := c.players[truncComm(name)]; pl {
		return readerPlayer
	}
	return readerOther
}

func (c *classifier) cmdline(pid uint32) ([]string, bool) {
	b, err := os.ReadFile(filepath.Join(c.procRoot, strconv.FormatUint(uint64(pid), 10), "cmdline"))
	if err != nil || len(b) == 0 {
		return nil, false
	}
	return strings.Split(strings.TrimRight(string(b), "\x00"), "\x00"), true
}

// serverComm is the comm of the Plex Media Server, which reads a direct play itself.
const serverComm = "Plex Media Server"

// transcoderComm is the comm of the Plex Transcoder. Plex Media Server starts
// it both to stream to a client and for its own analysis jobs, so its command
// line tells the two apart.
const transcoderComm = "Plex Transcoder"

// analysisFormats are the muxers Plex's analysis jobs write. Any other -f
// value (dash, segment, hls, mpegts, mp4, matroska, ...) is a client stream or
// a sync or optimize conversion.
var analysisFormats = map[string]bool{"null": true, "flac": true, "wav": true, "s16le": true, "image2": true}

// audioFormats are written to a file by the marker and voice jobs; written to
// a pipe they could be a client.
var audioFormats = map[string]bool{"flac": true, "wav": true, "s16le": true}

// optimizeDir is the folder name Plex's Optimize writes its versions into.
const optimizeDir = "/Plex Versions/"

var trackWav = regexp.MustCompile(`^track-\d+\.wav$`)

// analysisJob reports whether a Plex Transcoder command line is one of Plex's
// analysis jobs, which read the file but send nothing to a client:
//
//   - loudness: "-af loudnorm=... -f null -"
//
//   - intro and credits markers: mono 8 kHz audio, "-f flac" to a file
//     (under .../Transcode/Detection/ in 1.43)
//
//   - voice activity: 16 kHz mono PCM written to track-NNNN.wav
//
//   - video preview thumbnails: keyframes to .../Contents/Indexes/tmp/img-%06d.jpg,
//     with no -f at all
//
//   - any "-f image2" output (chapter and scan thumbnails)
//
//   - Optimize ("Optimize Versions"): the transcode writes its output under a "Plex Versions"
//     folder, whatever its -f is. It is a background job: it reads the whole file, nobody is
//     waiting for it, and it is charged to the daily budget. A Plex download or sync
//     conversion writes elsewhere and stays a stream: someone asked for that file.
//
// A command line that also names any other muxer is a player, and so is one
// that matches none of these.
func analysisJob(args []string) bool {
	for _, a := range args {
		if strings.Contains(a, optimizeDir) {
			return true
		}
	}
	job, audio, pipe := false, false, false
	for i, a := range args {
		if a == "-f" && i+1 < len(args) {
			f := args[i+1]
			if !analysisFormats[f] {
				return false
			}
			if f == "null" || f == "image2" {
				job = true
			}
			if audioFormats[f] {
				audio = true
			}
		}
		if a == "-" || strings.HasPrefix(a, "pipe:") {
			pipe = true
		}
		if strings.Contains(a, "/Transcode/Detection/") || strings.Contains(a, "/Contents/Indexes/") ||
			trackWav.MatchString(a) {
			job = true
		}
	}
	return job || (audio && !pipe)
}
