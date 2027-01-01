# tierfs

A read-only FUSE filesystem that makes offloaded media files look whole.

Each offloaded file has a manifest. tierfs shows one entry per manifest, named
`<id><ext>`, with the original size and mtime. Reads in the first part (head)
and last part (tail) come from a sparse local stub file. Reads in the middle
are fetched from a WebDAV server with HTTP Range requests. The library path is
a symlink into the mount, so Plex sees a normal file. The design is in
`tiering/OFFLOAD_DESIGN.md`.

## How a read works

- Head and tail reads use `pread` on the stub. They never touch the network.
- Middle reads go through a sequential remote stream per open handle, with a
  read-ahead buffer. A handle with two read positions (an index read in the
  middle while playing) keeps the stream it moved away from as a second one for
  a second, so the two do not thrash.
- When a read gets 75% of the way through the head, the stream starts at the end
  of the head so the middle is already flowing when the reader gets there.
- A read outside the stream's window (a seek) starts a new request. The old one
  is kept for up to a second in case the read comes back; it is frozen, so it
  fetches no more read-ahead, but it holds its stream slot for that second. A
  read that is interrupted or cancelled leaves its stream alone.
- If the remote fails, tierfs retries with backoff for up to 10 seconds and then
  returns EIO. It never returns zeros for data it could not fetch.
- Middle bytes are verified. The remote can answer a missing segment with zeros
  and a normal 206, so tierfs fetches whole chunks (`chunk_size`, 4 MiB; the last
  may be short) and checks each one's BLAKE3 against `<id>.chunks` before any of
  it is returned. A random seek fetches the chunk that holds the offset. On a
  mismatch the chunk is fetched again once with a new request. If that fails too
  the read returns EIO and a `bad_chunk` event is written. Other chunks keep
  working.
- A manifest is skipped (its entry is not shown) when `<id>.chunks` is missing,
  is not 32 bytes per chunk, or does not match the manifest's `chunks_b3`. If an
  entry was valid before, the old entry stays.
- Handles are opened with direct I/O, and the tail is `32 MiB + size mod 1 MiB`,
  so head-only and tail-only reads make no remote request.
- At most `TIERFS_MAX_STREAMS` streams are open at once. An unused stream gives
  its slot back after 30 seconds.

## Waiting reads

Each reader is classified from the FUSE request's pid: its `/proc/<pid>/comm`,
and its parent's, are compared with `TIERFS_BACKGROUND_COMMS`. A `Plex Transcoder`
is also background when its `/proc/<pid>/cmdline` is one of Plex's analysis jobs:
loudness (`-f null -`), intro and credits markers (audio written under
`Transcode/Detection/`) or voice activity (`track-NNNN.wav`). A command line that
names any other muxer (dash, segment, mp4, ...) is a client stream. A reader
whose comm is in `TIERFS_STREAM_COMMS` (Plex Media Server, a streaming Plex
Transcoder, Plex DLNA Server) is a *Plex stream*: someone pressed play. A reader
whose comm is in `TIERFS_PLAYER_COMMS` (default none) is a *player*. Every other
reader (a backup or checksum job, a subtitle sync, an arr's ffprobe, another
media server), and a pid that cannot be read, is treated like a background reader:
it never waits for a promote and never asks for one.

- Background readers (the Plex scanner, its children, the analysis jobs and every
  reader not listed as a stream or a player) keep the remote stream described
  above, so they never promote the file and never count as a play.
- A stream's or listed player's middle read comes from the stub for chunks listed in
  `<id>.fill`. A chunk not listed yet comes from the verified remote at once (no wait;
  `tierfs_remote_first_reads_total`), and the want goes out so the promote fills the stub
  for the reads after it. Only a chunk the live stitch holds (a lost stretch being
  rebuilt), or one the remote cannot serve, waits until it is listed. The fill file is
  checked at least every 200 ms.
- The first read of an unlisted offset writes a `want` event, and a far seek writes a new
  one. A Plex transcoder's first read of the file, wherever it is, writes one for the
  start of the middle, so the promote starts when play is pressed. A listed
  player (`TIERFS_PLAYER_COMMS`) and the Plex server itself write it only once a read
  is 75% of the way through the head, or a quarter of the way through a head of about
  five minutes (`short` in the manifest). The promote fetches from the newest want.
- `failed <offset>` in the fill file gives EIO at once. `TIERFS_WAIT_S` is a
  no-progress timeout: the read gets EIO only when the fill file has not grown
  for that long. An interrupted request stops waiting.
- A handle keeps its stub fd, but looks at the path again before a read. If the
  promote rebuilt a damaged stub (a new file renamed over the old one), the
  handle moves to the new inode, forgets the fill lines it had read, and waits
  for the new ones; a read never goes ahead on an fd that has a hole in the
  range. Head and tail reads follow the new inode too. If the promote has
  already finished and removed the stub's name, a middle read on the old inode
  comes from the verified remote. Once the manifest is removed (the promote is
  done) every chunk is local.
- Background and unlisted readers can be limited by `TIERFS_BG_BYTES_PER_DAY`
  (below; unset, as by default, is no limit), for a provider that caps downloads. They never write a want, even with the budget
  spent: only a player or a Plex stream asks for a promote. A pid the mount
  cannot see (another pid namespace) is an unknown reader, never a player.
- A player whose wait sees no progress in the fill file for `TIERFS_FILL_STALL_S`
  reads from the remote instead of waiting out `TIERFS_WAIT_S`; the want stays
  out, and reads go back to the stub once the promote lists chunks again.
  The same goes for a player that has waited `TIERFS_NOFILL_S` with no fill file
  at all (no promote started), and, at once, while `TIERFS_RUNNER_PAUSE_FILE` exists
  (checked at most once a second; the want still goes out for a runner that resumes).
- A pending manifest has no chunk hashes, so a chunk with a long zero run is
  fetched once more and then served (real media can hold one);
  `tierfs_pending_zero_runs_total` counts them. Beside a running promote a player
  does not get such a chunk, or one whose edge cuts a zero run, from the remote:
  the read waits for the promote, which tells a lost segment from real zeros.
  Once that promote has failed (a `failed` line), was killed (it no longer holds its lock on
  the manifest) or listed nothing for `TIERFS_WAIT_S`, the remote serves the row again.

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `TIERFS_MOUNT` | required | Where to mount. |
| `TIERFS_MANIFESTS` | required | Directory of `<id>.json` manifests. |
| `TIERFS_STUB_ROOTS` | required | Comma list of stub directories. A manifest is skipped unless `stub_path` is exactly `<root>/<id><ext>`. The stub is opened without following links and must be a regular file of the manifest's size. |
| `TIERFS_REMOTE_BASE` | required | Base URL, for example `http://altmount:8080`. The manifest's `remote_path` is appended. |
| `TIERFS_REMOTE_USER`, `TIERFS_REMOTE_PASS` | none | Basic auth. Never logged. |
| `TIERFS_EVENTS` | off | JSONL events file. Rotates at 64 MiB, keeps 3 old files. |
| `TIERFS_HTTP` | `127.0.0.1:9109` | `/healthz`, `/metrics` and `/head?name=<id><ext>` (the `head_len` loaded for that entry). Must be a localhost address. |
| `TIERFS_READAHEAD` | `32MiB` | Read-ahead per stream. Accepts `K`, `M`, `G`, `KiB`, `MiB`, `GiB`. |
| `TIERFS_MAX_STREAMS` | `16` | Open remote streams, all handles together. Each stream buffers up to `TIERFS_READAHEAD` (32 MiB) plus 8 MiB kept behind the reader, so plan for about 40 MiB of RAM per stream, 640 MiB at the default 16. |
| `TIERFS_SLOT_WAIT` | `20s` | How long a read waits for a free stream slot. After that it gets EIO and a `{"ev":"slot_timeout","id":...}` event. |
| `TIERFS_ALLOW_OTHER` | `1` | Let other users (such as Plex) read the mount. Set `0` to turn off. |
| `TIERFS_POLL` | `5s` | How often manifests are rescanned. `SIGHUP` rescans at once. |
| `TIERFS_BACKGROUND_COMMS` | `Plex Media Scan,watch-align` | Comma list of process names (`comm`, 15 characters) whose reads, and their children's, keep the remote stream. `watch-align` is the webhook's ffmpeg matching an old and a new copy's sound before an upgrade (see the main README, Watch hold). Every other reader is read from the remote too, unless it is a stream or a listed player. |
| `TIERFS_STREAM_COMMS` | `Plex Media Server,Plex Transcoder,Plex DLNA Server` | Comma list of process names (`comm`, 15 characters) that are Plex streams: their first read of an offloaded file asks for the promote at once (the server itself: near the end of the head, because opening an item's page makes it read the header). A Plex Transcoder running an analysis job stays background. Unset or empty: the default. |
| `TIERFS_PLAYER_COMMS` | none | Comma list of process names (`comm`, 15 characters) of other players that wait for the promote and ask for it once a read is 75% of the way through the head (a quarter of a short one). Only the process that opens the file counts: a client that reads the library over SMB or NFS shows up as `smbd` or `nfsd`, and listing those would make every file copy over the share a promote, so list a name only when the player runs on this host. A reader that is not listed here, as a stream or as background reads the middle from the remote and never starts a promote. The trade-off: an unlisted reader gets the scanner's remote path. It has no twin fallback, it gets EIO when the first copy is gone or bad, and it takes remote stream slots (`TIERFS_MAX_STREAMS`) and bandwidth that Plex scans use. |
| `TIERFS_BG_BYTES_PER_DAY` | no cap | Remote bytes the background readers (the scanner and Plex's analysis jobs: preview thumbnails, intro and credit detection, loudness, deep analysis, chapter thumbnails, and Optimize, which writes under a `Plex Versions` folder) and the unlisted readers (subtitle sync, backup tools, an arr's ffprobe) may fetch from the provider per UTC day. It counts what the remote sent, pre-warm included, not what the reader got. When it is spent, a file one of them is already reading is read to its end; on every file opened after that, middle reads fail at once with EIO, open no remote stream and write no want, so a library-wide Analyze cannot move terabytes from the provider. Head and tail reads are local and keep working, except for Plex's deep check (`--analyze-deeply`): it is refused from the first byte, because it saves the place of a read error as the film's length. Plex streams (a download or sync conversion is a stream), listed players and `watch-align` are never refused. The overshoot is the rest of the files being read at that moment. `0`: no remote reads for them at all. The count is kept across restarts in `TIERFS_BG_BUDGET_FILE`. See `tierfs_bg_budget_left_bytes` and `tierfs_bg_budget_refused_total`. | The compose file sets `0` (none): Plex's checks of an offloaded file get EIO on the middle, and the offload service asks Plex to run them (`plexscan.py`, forced) once the file is whole on disk.
| `TIERFS_BG_BUDGET_FILE` | `bg_budget.json` in `TIERFS_MANIFESTS` | Where the day's count is kept, as `{"day": "YYYY-MM-DD", "spent_bytes": n, "limit_bytes": n}` (UTC). A file of an earlier day counts as zero; one that cannot be read counts as spent. The runner's separate `bg_reads` counter (whole-file reads it starts) is a different budget and is not merged with this one. |
| `TIERFS_FILL_STALL_S` | `10` | Seconds a player waits on a promote whose fill file makes no progress before the read comes from the remote instead (a runner that is down, or in a crash loop). The want stays out for a runner that comes back. Must be shorter than `TIERFS_WAIT_S` to apply. See `tierfs_fill_stalls_total`. |
| `TIERFS_NOFILL_S` | `3` | Seconds a player waits with no fill file at all (no promote has started) before the read comes from the remote; with a fill file only the stall rule applies. Counted in `tierfs_fill_stalls_total`. |
| `TIERFS_RUNNER_PAUSE_FILE` | empty (off) | While this file exists, a player read that would wait on the promote goes to the remote at once; the want is still written. See `tierfs_paused_remote_reads_total`. |
| `TIERFS_WAIT_S` | `900` | Seconds a player read waits with no new line in the fill file before it gets EIO. |

Manifests that are invalid are skipped with a log line. If a manifest is
removed its entry disappears, but handles that are already open keep working.

## Events

One JSON line per event: `{"ts": 1711393377.5, "id": "...", "ev": "open", "bytes_local": 0, "bytes_remote": 0}`.
`ev` is `want` (carries `"offset"`: the player needs this part of the file next), `open`, `remote_read` (once per handle, on the first byte read from the
remote), `close` (carries the totals for the handle) or `bad_chunk` (a chunk
failed verification twice; it also carries `"offset"`, the chunk's start in the
file).

## Metrics

`/metrics` is Prometheus text: `tierfs_bytes_local_total`,
`tierfs_bytes_remote_total`, `tierfs_open_handles`, `tierfs_active_streams`,
`tierfs_remote_errors_total`, `tierfs_remote_requests_total`, `tierfs_bad_chunks_total`,
`tierfs_waiting_reads`, `tierfs_wait_reads_total`, `tierfs_wait_timeouts_total`,
`tierfs_wait_failed_total`, `tierfs_want_events_total`,
`tierfs_bytes_remote_background_total`, `tierfs_bytes_remote_other_total`,
`tierfs_bg_budget_refused_total`, `tierfs_bg_budget_left_bytes`, `tierfs_fill_stalls_total`, `tierfs_paused_remote_reads_total`, `tierfs_remote_first_reads_total`, `tierfs_pending_zero_runs_total`,
`tierfs_manifests` and the histograms `tierfs_remote_ttfb_seconds` and `tierfs_wait_seconds` (how long a
player read waited for the promote; a wait of 3 s or more is also logged with the row id and offset).

## Running it

tierfs runs in the `tiering` container together with the offload runner: the
image is `tiering/Dockerfile` (built from the repo root), the service is in
`docker-compose.tiering.yml`, and `tiering/README.md` ("Deploy with compose")
has the steps. The supervisor there (`tiering/offload/supervise.py`) starts
tierfs first and stops it last.

The container needs `/dev/fuse` and `SYS_ADMIN`. The mount has to be shared back
to the host (and from there to Plex) with `rshared` propagation, on a host
directory that is itself a shared mount point (`tiering/tierfs-host-mount.sh`).
The standalone shape, for a test (`tiering/e2e/tierfs_in_container.sh` runs it
like this in CI):

    docker build -f tiering/Dockerfile -t tiering .
    docker run -d --name tiering \
      --device /dev/fuse --cap-add SYS_ADMIN --security-opt apparmor=unconfined \
      --network host --pid host \
      -v /srv/tierfs/mnt:/mnt/tierfs:rshared \
      -v /srv/tierfs/manifests:/manifests:ro \
      -v /srv/stubs:/srv/stubs \
      -v /srv/tierfs/events:/events \
      -e TIERFS_MOUNT=/mnt/tierfs \
      -e TIERFS_MANIFESTS=/manifests \
      -e TIERFS_STUB_ROOTS=/stubs \
      -e TIERFS_EVENTS=/events/events.jsonl \
      -e TIERFS_REMOTE_BASE=http://altmount:8080 \
      -e TIERFS_REMOTE_USER=user -e TIERFS_REMOTE_PASS=pass \
      -e SUPERVISE_RUNNER='["sleep","infinity"]' \
      tiering

(`SUPERVISE_RUNNER` replaces the runner, so only tierfs does any work.)

Notes:

- `--pid host` (`pid: host` in compose) is needed so the pid in each FUSE request
  can be looked up in `/proc`. Without it every reader looks unreadable and is a
  player.

- The `stub_path` in each manifest must be readable inside the container at the
  same path, so mount the stub directory there.
- The host directory behind `/mnt/tierfs` must itself be a shared mount point
  (`mount --make-rshared`) for propagation to work. Other containers then mount
  it with `:rslave` or `:rshared`.
- With `--network host`, `TIERFS_HTTP` is on the host's localhost. Without it,
  the status port is only reachable inside the container.

## Tests

    go test ./...

The FUSE tests need `/dev/fuse` and `fusermount3` and skip themselves without
them. Set `TIERFS_REQUIRE_FUSE=1` to make a missing FUSE an error. CI does.
