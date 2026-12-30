# Offload tier: shared design contract

This is the contract the offload parts are built against. Change it here first,
in its own commit, before code relies on a change.

Nothing in this repo may name a host, IP, provider, indexer or key. All of those
come from environment variables or a config file that is not committed.

## Goal

The library keeps every file at its path, size and mtime. A file that is
offloaded keeps its first 20 minutes of play (at most 20% of the file) and its last 32 MB on local disk; a file under
30 minutes of play is never offloaded. The middle is
read from Usenet through AltMount's WebDAV. Plex is not told anything changed.

## Rules for what stays whole

The hot-set code implements these rules.

- **Never offloaded:**
  - the Adult section (`Cfg.never_sections`; Asian TV is offloadable);
  - files Radarr and Sonarr don't manage;
  - files still seeding (the glacier gate is not "free");
  - files with more than one hardlink;
  - files with no restore path;
  - any file whose bitrate is above `max_stream_kbps`, which is set to a quarter of the measured line speed (0 turns this off);
  - 4K, when `TIERING_KEEP_4K=1`. This is a blunt override that can be used before the line speed has been measured.
- **New import:** whole for `new_days` (30).
- **Played or synced:** whole until `idle_days` (60) after the last play.
- **On deck or in progress for any Plex account:** whole while it stays so, then `idle_days` (60) after it stops, however long ago it was last viewed.
- **TV:** a play or sync of any episode makes its whole season whole. If the episode is one of the last `near_end_eps` (3) of the season, the next season is made whole too. Each season stays whole until `idle_days` after the last play in it.
- **Synced:** any tierfs `want` event, which is a player read past the local head (see tierfs, **Waiting reads**). A Plex download reads the whole file, so this covers sync. A background reader's `remote_read` does not count.
- **Read while whole:** a download or sync of a file that is still whole never touches tierfs, so it leaves no event; by default (`plex`) it therefore does not restart the idle clock unless Plex records a play (the downloaded copy is unaffected). The runner notes each whole file's access time (`kv['local_atimes']`, checked every 10 minutes). A later access time is a read, and restarts the idle clock like a play or sync only when `TIERING_ATIME_COUNTS` says so (below). The first sight of a file only notes its time, and the runner's own reads (qualify, promote) are noted again when they end, so they never count. This needs a file system that updates access times; with `relatime` that is at most once a day per file, which is enough for a 60 day clock. An access time cannot tell a player from a backup, hash or scrub tool that reads every file each night, so `TIERING_ATIME_COUNTS` decides whether such a read counts. `plex` (default): it never counts; Plex's history, in-progress and sessions (every account) are the record of a play. When Plex could not be asked this pass the read is neither counted nor noted, so the next pass with an answer judges it (the file stays local meanwhile, since a demote is refused on an incomplete pass). Any other value logs an error and acts as `always`. `always`: every later access time counts, for a library that is also played outside Plex. Whole-file tools must not follow links into `TIERFS_MOUNT` (cat, sha256sum, `rsync -L`, `tar -h` on a library symlink): once a file is offloaded such a read goes through tierfs as a player, starts a promote and restarts the idle clock, giving a demote and re-download cycle (open item for the tierfs group). Our own whole-file readers should open through `paths.open_noatime` so they never move the access time. `kv['local_atimes']` is changed only through `state.kv_update`.

## Layout on disk

These names apply to each library file system.

- `L` is the library path Plex sees. When the file is offloaded, `L` is a symlink to `${TIERFS_MOUNT}/<id><ext>`. In the container `TIERFS_MOUNT` is the FUSE mount point, the `fs/` subfolder of the directory Plex and the arrs map (`.env`'s `TIERFS_MOUNT`), so a container created while tierfs is up never holds the FUSE mount itself and follows every remount. A link made before the move (to `<id><ext>` one level up) is pointed at the mount when the runner starts (`ops.relink_to_mount`: under the id lock, only once tierfs serves the entry at the recorded size, and swapped back if anything but that link is found at `L`).
- The stub is `${stub_root}/<id><ext>`. It must be on the same file system as `L`, so that rename and link are atomic and never copy.
  - The stub keeps the original bytes in `[0, head_len)` and `[size - tail_len, size)`.
  - Everything else in the stub is a hole, made with `fallocate(PUNCH_HOLE | KEEP_SIZE)`.
  - The stub's mtime is the original mtime.
- **Real file system only:** every file operation (link, `renameat2(RENAME_EXCHANGE)`, hole punch, nlink and inode checks) runs on the disk's own mount, never through a union or user-share FUSE layer. Such a layer can report nlink 1 for a hardlinked file and may not support `RENAME_EXCHANGE`. `TIERING_PATH_MAP` maps the share path Plex and the arrs report to the disk path that holds the file. A file that can't be mapped to exactly one disk path is never offloaded.
  - **Path namespaces:**
    - `lib_path` in the database is always the share path, the one Plex reports. It is never a disk path, so it stays valid when a whole file moves between disks.
    - Every file operation resolves `lib_path` to its disk path at that moment.
      - `TIERING_PATH_MAP` holds one `share_prefix=disk_prefix` entry per disk.
      - Only candidates that exist count. Zero or several means skip and log.
    - `ops` resolves the path itself, on both demote and promote, and refuses unless there is exactly one disk path. It never writes a disk path into the database. The manifest's `lib_path` may hold the disk path.
    - `register` stores the arr's path, mapped through `TIERING_ARR_PATH_MAP` (`arr_prefix=share_prefix`, optional, identity when unset) when the arrs see different paths from Plex. Its stat (size and mtime) goes to exactly one existing disk candidate from `paths.disk_paths(share, TIERING_PATH_MAP)`, or to the share path itself when `TIERING_PATH_MAP` is unset. Zero candidates count as `on_pool` when the file is on a pool (cache) instead, a new file the mover has not put on the array yet (`TIERING_POOLS` names the pools; unset, every `/mnt/<x>` that is not a disk, a user share mount, `disks`, `remotes`, `addons` or `rootshare`), and as `missing_local` otherwise. Several count as `ambiguous`. The file is skipped, and the result's `listed`, `missing_local`, `on_pool` and `ambiguous` counts let the caller see trouble. An `on_pool` file is registered the night after the mover moves it. An arr path that is under a `TIERING_PATH_MAP` disk prefix is rewritten to its share path with the reverse of that map (`/mnt/disk1/movies/m.mkv` becomes `/mnt/user/movies/m.mkv`) and counted as `disk_path_mapped`. A disk path no entry covers (an unraid disk or cache mount, or a share equal to its disk) is skipped and counted as `disk_path`. `lib_path` never holds a disk path: only array paths are stored. `/mnt/user0/...` is rewritten to `/mnt/user/...`; any other `/mnt/<x>/...` that is not `/mnt/user` and is not covered by a map entry (a named pool such as `/mnt/nvme`, `/mnt/disks`, `/mnt/remotes`) is skipped and counted as `disk_path`, also when `TIERING_PATH_MAP` is unset. Repeated slashes are collapsed to one before the path is stored (`..` is not resolved), so `/mnt/user/media//m.mkv` is the same row as `/mnt/user/media/m.mkv`.
    - The runner:
      - matches Plex files to rows by the share path;
      - in reconcile, reads the link at the resolved disk path;
      - passes the disk path to the glacier gate, which maps it into Deluge's namespace with `TIERING_GATE_PATH_MAP`.
  - The stub root is per disk (`${stub_root}` on the same disk as `L`). `TIERFS_STUB_ROOTS` lists them (comma list). tierfs skips a manifest unless `stub_path` is exactly `<one of those roots>/<id><ext>`, and opens it with `O_NOFOLLOW`, then requires a regular file of the manifest's size.
  - Anything else that moves library files between disks (for example a glacier mover) must skip a symlink that points into `${TIERFS_MOUNT}`.
- `<id>` is 16 lowercase hex characters. It is random, assigned once, and never reused.
- `head_len` is `ceil(size * head_frac)`. The runner sets `head_frac` per file so the head holds `TIERING_HEAD_MIN_S` (default 1200, 20 minutes) of play: `head_frac = min(0.20, TIERING_HEAD_MIN_S * 1000 / duration_ms)`, at most 20% of the file, with the play time from Plex (the part's `duration`, else the media's, else the item's), else `play_ms`, the play time Radarr or Sonarr measured from the file (`mediaInfo.runTime`). A show's listed slot length is never used: it runs longer than the file and would shrink the head.
  - A file neither gives a play time for is not offloaded ("no play time from Plex or the arr").
  - A file under `TIERING_MIN_PLAY_S` (default 1800, 30 minutes) of play is not offloaded ("under 30 minutes of play"): a half-hour show stays whole.
  - Examples: a 2-hour film keeps 20 minutes (about 17%), a 45-minute episode 20% (9 minutes); a 22- or 29-minute episode stays whole.
  - A swap or born import sizes its head the same way, from the old row's play time or else the new file's own (read from its first bytes); 20% when neither is known.
  - The layout is chosen only on a fresh demote. A resumed demote keeps the `head_len` in its manifest.
  - It is rounded up to a 1 MiB boundary.
  - `tail_len` is 32 MiB plus `size mod 1 MiB`, so the middle starts and ends on 1 MiB boundaries. Page-rounded tail reads then never reach into the middle.
  - When `head_len + tail_len >= size`, the file is never offloaded.

### Manifest

There is one manifest per offloaded file, at `${TIERFS_MANIFESTS}/<id>.json`. It is written atomically: write a temp file in the same directory, fsync it, then rename it into place.

```json
{"v": 1, "id": "0123456789abcdef", "ext": ".mkv", "size": 8370000000,
 "mtime_ns": 1711393377000000000, "head_len": 1674575872, "tail_len": 33820800,
 "stub_path": "/abs/path/to/stub/0123456789abcdef.mkv",
 "remote_path": "/path/inside/altmount/webdav/file.mkv",
 "sha256": "<whole original file>", "head_b3": "<blake3 of head>", "tail_b3": "<blake3 of tail>",
 "chunk_size": 4194304, "chunks_b3": "<blake3 of the chunk list file>"}
```

### Chunk list

Each offloaded file also has a chunk list at `${TIERFS_MANIFESTS}/<id>.chunks`.
- It covers the middle, `[head_len, size - tail_len)`, cut into `chunk_size` pieces (4 MiB). The last piece may be short.
- The file is the 32-byte BLAKE3 digests of the pieces, in order, with nothing else.
- It is written atomically, before the manifest. The manifest's `chunks_b3` is the BLAKE3 of this file, so a cut-short or damaged list is caught.
- The hashes come from the same read of the whole file that gives `sha256`.

The remote can answer a missing segment with zeros and a normal 206. The chunk list is how tierfs and promote tell good bytes from dead ones.

tierfs reads the remote at `${TIERFS_REMOTE_BASE}` + `remote_path`. The credentials come from `TIERFS_REMOTE_USER` and `TIERFS_REMOTE_PASS`.

## tierfs (Go, `tierfs/`)

- **Mount:** read-only FUSE with a flat directory holding one entry, `<id><ext>`, per valid manifest.
  - Mode is 0444 and nlink is 1.
  - Handles are opened with direct I/O, so reads arrive with their exact offset and size and tierfs does its own read-ahead.
  - Size and mtime come from the manifest.
- **Reads:** any read in the head or tail ranges comes from the stub with `pread`. A read in the middle goes one of two ways, depending on the reader (see **Waiting reads**). A read that crosses a boundary is split.
- **Verified middle:** tierfs never returns a remote byte it has not checked.
  - It fetches whole chunks and checks each one's BLAKE3 against the chunk list before any byte of it is returned.
  - On a mismatch it fetches the chunk again once with a new request. If that also fails, the read returns EIO and a `bad_chunk` event is written.
  - A manifest whose chunk list is missing or does not match `chunks_b3` is skipped, so its entry is not shown.
  - This is what stops a reader from ever getting zero-filled data.
- **Waiting reads (playback and sync never fail on a slow remote):** a play or a sync makes the file whole anyway, so a Plex player never streams the middle from the remote. Its reads wait for the promote, which fetches each chunk only once.
  - **Reader class:** each FUSE request carries the caller's pid.
    - tierfs reads `/proc/<pid>/comm` and the parent's `comm`, cached per pid. `comm` is cut to 15 characters.
    - The reader is *background* when either name is in `TIERFS_BACKGROUND_COMMS` (comma list, default `Plex Media Scan,watch-align`). That covers the scan, match, analysis, deep analysis, chapter thumbnails, credits and voice-activity scanner jobs, and the webhook's audio matching before an upgrade (`watch-align`, ffmpeg under another name).
    - A `Plex Transcoder` started by the server is also *background* when its command line is one of Plex's analysis jobs: loudness (`-f null -`), intro and credits marker audio (written under `Transcode/Detection/`) or voice activity (`track-NNNN.wav`). One that names any other muxer is a client stream or a sync, so a *stream*.
    - A reader whose name is in `TIERFS_STREAM_COMMS` (comma list, default `Plex Media Server,Plex Transcoder,Plex DLNA Server`) and is not background is a *stream*: Plex serving a client. The server itself (`Plex Media Server`) asks for the promote like a *player*, near the end of the head: opening an item's page makes it read the header with nobody watching. A real play is also seen by the runner through Plex's session list.
    - A reader whose name is in `TIERFS_PLAYER_COMMS` (comma list, default empty) and is neither of the above is a *player*: another program the operator plays through.
    - Every other reader (a backup or checksum job, a subtitle sync, an arr's ffprobe, another media server), including a pid it cannot read, is treated as *background*: it reads the middle from the remote, never waits for a promote and never writes a `want`. Otherwise one nightly read of the library would block for up to `TIERFS_WAIT_S` per file and promote every file it touched.
    - tierfs runs with `pid: host`, so it can see the pids of Plex processes in other containers.
  - **Background reads** use the remote stream below, unchanged, and write `remote_read` as before.
  - **Remote-first:** a stream's or listed player's read of a chunk not listed yet is answered from the verified remote at once, and the `want` still goes out. Only a chunk the live stitch holds, or one the remote cannot serve, waits. A wait that sees no fill file for `TIERFS_NOFILL_S` (default 3) or no progress in it for `TIERFS_FILL_STALL_S` (default 10) reads from the remote too.
  - **Player reads** of the middle come only from the stub, and only for chunks listed in the fill file `${TIERFS_MANIFESTS}/<id>.fill` (see **Promote order**). A read whose chunks are not listed yet waits:
    - On the first wait of a handle, tierfs writes a `want` event with `"offset"` set to the chunk start. It writes another whenever the wanted offset falls outside the 64 MiB after the last `want` of that handle.
    - Pre-warm: a *stream* writes a `want` at `head_len` on the first read of a handle, so the promote starts when play starts and has the whole head (20 minutes or more) to get ahead of the player. A listed *player* and the Plex server itself write it once a read reaches `0.75 * head_len`.
    - The read is answered as soon as the fill file lists its chunks. tierfs watches the file, polling at least every 200 ms.
    - A `failed <offset>` line in the fill file returns EIO at once.
    - Otherwise, EIO only after `TIERFS_WAIT_S` (default 900) with no new line in the fill file. There is no limit while the fill file keeps growing.
    - When the caller goes away and the request is interrupted, the wait stops.
  - Each handle keeps its stub fd open. When the manifest is removed after a finished promote, open handles treat every chunk as local, because the stub inode is now the whole file.
  - Player reads never return remote bytes, so the 10 s remote error limit does not apply to them.
- **Remote stream (background readers only):** each open handle has one sequential stream with a read-ahead buffer, `TIERFS_READAHEAD`, default 32 MiB.
  - Pre-warm: once a read reaches `0.75 * head_len`, start the stream at `head_len`.
  - A read outside the current stream window cancels the old request at once and starts a new one at that offset.
  - The number of open remote streams is capped by `TIERFS_MAX_STREAMS`, default 16.
- **Errors (background readers):** retry with backoff for up to 10 s, then return EIO. Never return zeros for bytes it could not fetch.
- **Manifest reload:** poll every 5 s and on SIGHUP.
  - When a manifest is removed, its entry disappears.
  - Handles that are already open keep working until they are closed.
- **Events:** JSON lines appended to `${TIERFS_EVENTS}`. The file rotates at 64 MiB and 3 old files are kept.
  - Format: `{"ts": <unix s float>, "id": "...", "ev": "open"|"remote_read"|"want"|"close"|"bad_chunk", "bytes_local": n, "bytes_remote": n}`. `bad_chunk` and `want` also carry `"offset": n`, the chunk's start in the file.
  - `remote_read` is written once per handle, on the first remote byte. `close` carries the totals.
- **Status:** `/healthz` and `/metrics` on `TIERFS_HTTP`, which listens on localhost only.

## Python (`tiering/offload/`)

| Module | Owner | Contract |
|---|---|---|
| `state.py` | file ops | SQLite at `${TIERING_DB}`. API below. |
| `ops.py` | file ops | `offload`, `promote`, `demote` on one file. Uses a `RemoteReader`. |
| `restub.py` | file ops | Rebuilds lost stubs and `L` from the remote's head and tail. See "Restub". |
| `hotset.py` | rules | Pure functions, no I/O. |
| `plex_watch.py` | rules | Read-only Plex client and the tierfs event reader. |
| `altmount.py`, `nntp_stat.py`, `newznab.py` | intake | Clients. `altmount.WebDavReader` implements `RemoteReader`. |
| `qualify.py`, `weekly.py` | intake | The checks before an offload, the nightly check and the report. |
| `redownload.py` | runner | Lost files: find the arr item, delete its file record, search again, track it. |
| `register.py` | intake | Creates `whole` rows from Radarr and Sonarr. See "Register". |
| `runner.py` | runner | The long-running loop that applies the hot set. See "Runner". |

Tests go in `tiering/offload/tests/test_<module>*.py` and run under pytest in CI (`.github/workflows/tiering.yml`).

### state.py API

```python
STATES = ("whole", "offloading", "offloaded", "promoting", "failed", "never")
open_db(path) -> sqlite3.Connection          # creates tables, WAL mode
get(db, id) -> dict | None
by_path(db, lib_path) -> dict | None
by_rating_key(db, rating_key) -> list[dict]
upsert(db, row: dict) -> None                # keyed on id
set_state(db, id, state, **fields) -> None   # also sets updated_ts
update_if(db, id, expect_state, **fields) -> bool  # one UPDATE ... WHERE id=? AND state=?; fields may include
                                             # state; sets updated_ts; False (no change) if the row is gone or
                                             # its state moved on. Long jobs (weekly) write through this only.
list_files(db, state=None) -> list[dict]
log_event(db, id, kind, detail: dict) -> None
```

The `files` table has these columns:
- identity and placement: `id`, `lib_path`, `stub_path`, `remote_path`;
- file facts: `size`, `mtime_ns`, `sha256`, `head_len`, `tail_len`, `head_b3`, `tail_b3`;
- sources:
  - `nzb_path`: the archived NZB of the byte-identical release that AltMount streams. An offload needs it.
  - `nzb_path2`: the archived NZB of the restore-path release, which is a different release at or above the quality floor. It may be empty when the restore path is only known from a search.
  - `twin_nzb_path`, `twin_remote_path`: the twin, a second upload of the very same bytes (see Qualify), and where AltMount serves it. A promote reads it when the first copy fails. Both are empty when there is none.
- media identity, filled from the arr when the row is created and used by qualify and weekly to search: `title`, `year`, `imdb_id`, `tvdb_id`, `season`, `episode`, `release_name`;
- `play_ms`: the play time the arr measured from the file (`mediaInfo.runTime`), used for the head when Plex has none. Empty until the arr has scanned the file;
- Plex facts: `rating_key`, `kind` (movie or episode), `is4k`;
- state: `state`, `step` (the last finished step of an offload or promote, so a crash can resume), `restore_score`, `restore_note`;
- timestamps:
  - `last_check_ts`: the last weekly STAT check, whatever its result;
  - `last_stat_ok_ts`: the last weekly STAT check that found every segment;
  - `last_ok_ts`: the last read-back chunk that matched its chunk list;
  - `created_ts`, `updated_ts`.

### Qualify

`qualify` decides whether one whole file may be offloaded tonight.
- **Same bytes:** it hashes `L` itself with a fresh full read, then (without a PAR2 proof, below) reads the remote copy by range reads (as tierfs plays it) and compares every 16 MiB chunk with `L`. It never trusts a stored `sha256`. It writes the hash it saw into the row's `sha256`.
  - AltMount zero-fills a segment it could not fetch in time and still answers 206, so a chunk that differs is read again, up to `HASH_REREADS` (2) times, each with a fresh request. A reread that matches was a fluke and counts as `fixed`.
  - The same wrong bytes on every read: `hash_mismatch` (the copy is not `L`). Different wrong bytes on every read: `hash_unsure` (a flaky read path proves nothing; not tonight, nothing recorded). A remote size that is not `L`'s is `hash_mismatch` too.
  - The `qualify_failed` event carries the failed step's detail (chunks, rereads, first bad offset, zero-filled or not).
  - **PAR2 proof (default, `TIERING_QUALIFY_PAR2=0` turns it off):** the whole remote read above is the fallback. When the release's NZB names a .par2 file, qualify fetches its smallest one (the index; recovery volumes are never fetched, at most 64 articles) straight from the primary provider (CRC-checked yEnc, the same access as `UsenetFile`) and parses it (`par2.py`): every packet's own MD5 must hold, all packets one recovery set id equal to the MD5 of the Main body, each file's id the MD5 of its 16k MD5, length and name, and its slice count what its length and the slice size give. It then proves the two facts without reading the upload back:
    1. *The upload's bytes are L's.* Exactly one File Description must have L's length and L's first-16 KiB MD5 (names are not compared: they differ from the library's, and the three hashes say more). The one read of L then yields its sha256 (written to the row as ever), its full MD5 and every slice MD5 (the last slice zero-padded, as PAR2 sums it); all must equal the description and its IFSC. A difference there is `hash_mismatch` (`kind=par2`, the listing struck as for a read-back mismatch). The NZB must also list that file whole (`UsenetFile.plain_parts`): the PAR2 describes the poster's file, not this NZB's list of it, and step 4 only asks about listed articles. The first part of the NZB file whose yEnc size is L's is fetched; it must start the file, and the parts, numbered 1..n, must be as many as L's size and that part's size give.
    2. *The upload is complete and readable the way playback reads it.* Step 4's STAT of every article of the release's own files is unchanged, and the compare above runs on samples only: the first and the last 1 MiB chunk (`PAR2_SAMPLE_CHUNK`) plus `PAR2_SAMPLES` (8) more, picked by `random.Random(row id)` so a retry reads the same ones. They go through `compare_remote` unchanged (rereads of a zero-fill fluke, the check against the articles, every verdict). This proves the playback path, not the bytes.
  - **Stored RAR5 sets (`par2-rar`):** the PAR2 then describes the volumes, not L. When no description has L's length, `UsenetFile.rar_volumes` maps L into the volumes (the same strict mapping `read` uses: stored, unencrypted, one file, volumes 1..V with predicted offsets) and fetches, CRC-checked, each volume's head (before L's slice) and tail (after it). Each volume must then equal head + L's slice + tail by MD5 and length, against a File Description (all distinct). Slice MD5s are not used there. A volume with no description is not called a mismatch: the whole upload is read.
  - **No full read by default (`TIERING_QUALIFY_FULL_READ`, default 0):** where the list below says "fallback", the row is refused instead (`par2_unproven`: logged as `qualify_failed` with the path and why, nothing struck, the upload not read; a release with no usable PAR2 is refused before L is read). A plain `mismatch` is refused the same way, unstruck (L may be the damaged one). `1` brings the whole-upload read back (Penn 12-21: no full downloads until PAR2 is proven; the ISP).
  - **Fallbacks to the full read (unchanged code path), never a verdict:** no .par2 in the NZB (or an obfuscated subject), the index not fetched or too big, a packet whose MD5 fails, a set id that is not the Main body's, no or several descriptions of L's length, a first-16 KiB MD5 that differs, a plain post whose parts the NZB does not all list, a slice count that does not fit, a RAR set that cannot be mapped exactly (compressed, encrypted, RAR4, more than 127 volumes, several files) or whose volumes the PAR2 does not describe, no provider or NZB in hand.
  - **Night cap and read count:** both count the whole-upload read only. A row its PAR2 proves downloads the index and at most ten chunks, so it takes nothing from the whole-file read counter (`reads.take()` runs right before the full read, nowhere else) and `QualifyResult.read_bytes` is 0 for it: `TIERING_DEMOTE_GB_PER_NIGHT` then counts the file once, when it is offloaded. The local read of L is not counted. With the full read off no qualify reads an upload whole, so the runner does not hold a demote back for a spent counter either.
  - **Which path ran:** the hash step's detail (so the `qualify_failed` event, and a `qualify` event written on a pass) carries `path` (`par2`, `par2-rar` or `full`) and, for a `full` that was not asked for by the data itself, `why` (`switched off`, `par2 unreadable: ...`, `par2 not fetched: ...`, `ambiguous: ...`, `no match: ...`, `no match, the post cannot be placed: ...`, `no match, not a stored rar set: ...`).
- **What a STAT asks for:** here and in every check below (qualify, the nightly check, lost-file confirmation, a substitute's pick), "every segment" means every article of the release's own files: the media, its RAR volumes and its par2. A side file the NZB names in quotes (the last quoted name in the subject) with the extension .nfo, .sfv, .srr, .txt, .diz, .url, .md5, .nzb, .jpg, .jpeg, .png or .gif is not asked (`nntp_stat.SIDE_EXTS`): nothing reads it, and uploads often lack an NFO's single article on a provider while the media is whole. A file whose subject has no quoted name (an obfuscated post) is always asked. Message-id sets that tell uploads apart (`nzb_segment_ids`) still hold every segment.
- **Restore path:** another release at or above the quality floor that is a different upload. Any candidate whose NZB shares message-ids with the `nzb_path` NZB is the same upload, whatever its name. Size alone never decides.
  - Message-ids are compared without `<>` or white space, and case-sensitive.
  - The candidate's NZB is STATed, every segment on every configured provider, like `nzb_path`'s, before it counts. A candidate with missing articles is not a restore path.
  - The first candidate that is disjoint and live is archived as `nzb_path2`. `QualifyResult.fields` always carries `nzb_path2`, `None` when there is no such candidate, so a stale one is cleared.
  - qualify searches once and reuses that search for the exact NZB and for the restore path.
- **Twin (best effort, never a fail):** last, after the restore path passed (so it only spends the grabs the required steps left), qualify looks for a second upload of the same file among the listings with the exact release name: no message-id in common with `nzb_path`, every article on every provider, and once imported into AltMount (its own job, so its own folder) the local file's size and the local file's bytes at 5 places of 1 MiB, both ends among them. At most 3 NZB grabs (`TWIN_GRABS`) go to it, and the listing our own NZB was grabbed from this time is not grabbed again. The first that passes is archived as `twin_nzb_path` with its AltMount path in `twin_remote_path`; `QualifyResult.fields` always carries both, `None` when there is none. A file without a twin still qualifies. A twin may also be the restore path.
- **Quality floor:** taken from the source's resolution. Keep, then upgrade, never downgrade while another option is left: alternatives are tried at the source's resolution first, then the nearest higher, then the nearest lower, so a 4K source uses a 4K alternative whenever one is live, and a 1080p source keeps a 1080p restore path before a 4K one (a live rebuild can only cut the same picture size into the file a viewer plays, and a whole-file swap to it keeps Plex's transcodes and the data read per play as they were). An unknown source resolution tries the highest first. 1080p is the last resort for a 4K source (the restore note says so, and the restore step records `downgrade`); nothing below 1080p for a 1080p or 4K source. When the source resolution is unknown, the floor is 1080p.
- **Exact NZB: unsure is not a miss.** `no_exact_nzb` means a complete search (every configured indexer answered) found no release with the exact name. Anything less returns `nzb_unsure`, meaning "try later": a partial search (an indexer dropped, out of budget or failing), a spent grab budget, or `MAX_FAILED_GRABS` (3) failed grabs. An exact candidate must also have a listing size within `SIZE_RATIO_MIN`..`SIZE_RATIO_MAX` (0.98 to 1.25) of the local file, else it is another edition and is skipped (also for the twin search). Before import the NZB is parsed: its segments must carry byte counts and its largest non-par2 file must be in the same ratio, else the step fails `nzb_bad` and the release is marked bad at once (`NewznabClient.strike`). Then our own checks run before AltMount ever sees the NZB, a stored `nzb_path` included: a STAT of every segment on the primary that finds 1% or more missing, and again on a recheck, strikes the listing (`missing_segments_primary`, 7 days; a stored NZB fails the step `stat_primary` without an import); a RAR4/RAR5 header read from the first volume's first article that says the set is encrypted strikes it for 30 days (`passworded`), and a listing the indexer flags as passworded is not grabbed at all. Every strike also strikes the upload by its content (the sorted message-ids), so a cross-post of it on another listing is struck for as long and for the same reason. A struck listing is passed over without a grab: only a fetched NZB counts toward `MAX_GRABS` (4) per qualify, and when the cap is reached with listings left the row is `nzb_unsure` (`grab_cap`, tried the next night), not `no_exact_nzb`. The runner's log line names what was struck, e.g. `qualify failed: no_exact_nzb (struck: missing_segments_primary)`. A listing known to have no NZB is skipped without a grab and never counts as a failed grab, so the loop goes on to the next listing. Neither passes; only `nzb_unsure` is worth a retry tomorrow. A search that finds every indexer dropped, out of budget or rate limited, or that every indexer answers with an error (a timeout, a 5xx, bad xml), is `nzb_unsure` (never `nzb_error`), also in the restore step (`restore_check_unsure`).
- **No restore path is remembered too.** A qualify refused with exactly `no_restore_path` sets `restore_miss[id]` (kv `restore_miss`); the demote worker skips the row for `RESTORE_MISS_DAYS` (7), like `nzb_miss`, because each try costs minutes of searches. `restore_check_unsure` never records it.
- **"Try later" is not a permanent state.** When every candidate of a row failed at item level (the indexer says the item is gone, or the listing is known to have no NZB), the row's own fault, that is counted per release name in the client's state file. One body that is no NZB, not yet confirmed on a second night, is not the row's fault: it keeps the streak where it is, so an indexer serving a maintenance page never charges the rows it saw first. On the third night in a row `qualify` returns `no_exact_nzb` (step info `why=grab_failed`). Unsure caused by a spent budget, a dropped indexer or a transport error never counts, and keeps the streak where it is. `oldest_first(rows, indexers)` orders rows by the time of their last attempt (never attempted first), so a spent budget cannot starve the same rows night after night. `qualify` records the attempt on every path (a reused NZB, a failure after the NZB step, any error), not only when it searches.
- **Restore step: a confirmed "no NZB" is a "no".** An alternative the indexer says is gone (code 300, a 404 or 410), or that is known to have no NZB (its strike confirmed on a second night), counts as dead (`no_restore_path` when nothing else is live). One body that is no NZB is only a strike (it may be a maintenance page), so it makes the check unsure, never dead. A real inability to check (indexers unavailable, grab budget spent, a transport error, `MAX_FAILED_GRABS` reached) is also `restore_check_unsure`.
- **Unsure is a fail:** an indexer or provider that did not answer, or a partial search, never passes.
- `QualifyResult.fields` holds only `files` columns.
- **Look-ahead (`Runner._ahead_batch`, a thread of its own).** `qualify(row)` with `row["ahead"]` runs step 1 only: search, NZB into the `NzbStore`, our STAT of its articles and the RAR peek. It reads nothing of the file, imports nothing, changes no row. It works the planner's own list (same filters, same order, also outside the demote window, `AHEAD_FILES` ahead), one file at a time, and only while no promote, restore or replacement runs, no `indexers_hold` or `ahead_hold` is on and `NewznabClient.has_room()` (under half of each search/grab budget used) holds.
- A refusal found ahead (`no_exact_nzb`, or `nzb_bad` with every listing read) is recorded as the demote records it (`nzb_miss`, `qualify_failed`) and the plan drops the row, so it takes no disk slot. Good and unsure answers record nothing for the demote: the search answer and the NZB are kept, so its own step finds both and asks no indexer; it repeats the STAT. kv `nzb_ahead` (id -> size, mtime_ns, time; `AHEAD_TTL`) only says "done ahead". One log line per hour and per batch.

Offload step 3 hashes `L` again in the read that builds the chunk list. If that hash differs from the row's `sha256`, the offload stops and nothing is swapped.

### Register

- `register(db, apply)` runs once a night before the demote window, and the runner calls it.
- It reads every movie file and episode file from Radarr and Sonarr through their APIs (`RADARR_URL`, `SONARR_URL`, keys from env; more than one Sonarr is a comma list).
- For each file it upserts a row by `lib_path`. A new row gets a fresh `<id>`, `state=whole`, `size`, `mtime_ns` and the media identity: `title`, `year`, `imdb_id`, `tvdb_id`, `season`, `episode`, and `release_name` (the arr's scene name, else the file name), and `play_ms` from the arr's `mediaInfo.runTime`. A later arr answer with a run time refreshes `play_ms`; a changed file takes the new file's or none. `sha256` stays empty until qualify fills it.
- An existing row only gets its identity fields refreshed while `state=whole`. When the arr's size or mtime differs from a `whole` row's, it updates them and clears `sha256`, `nzb_path`, `nzb_path2`, `restore_score`, `restore_note`, `remote_path` and the head/tail facts.
- A path that is a symlink into the tierfs mount (`<id><ext>`, with the path's own extension) of a row that lists another path is that row's file after an arr rename. The row's `lib_path` is changed to the new path, so the file can still be promoted, and no new row is made (result count `renamed`). It is refused (`renamed_skipped`, nothing changes) unless the row is `offloaded` or `failed` and its old path no longer holds a link to the same entry (two links mean a copy, not a rename).
- It never deletes a row. A path the arrs no longer list is logged.
- The runner fills `rating_key` from Plex; the register sets `kind`. Nothing sets `is4k` (12-21: 1 row of 503 has it): 4K is told by the file name and a probe.
- The result is a dict with these int counts: `listed`, `missing_local`, `on_pool`, `ambiguous`, `errors`, `new`, `updated`, `unchanged`, `skipped_state`, `unlisted`, and `applied` (bool). `listed` is the number of files the arrs listed.
- The runner fails closed on the result. It blocks that night's demotes when the result is not a dict, lacks `listed`, `missing_local`, `ambiguous` or `errors`, holds a non-int there, has `errors > 0` or `listed == 0`, or when `missing_local + ambiguous` is over 5% of `listed` (`on_pool` files are not missing and are left out). It alerts `register_failed`.
- `lib_path` is the share path (see "Path namespaces"). `TIERING_ARR_PATH_MAP` maps arr paths to share paths when they differ. Size and mtime come from the resolved disk path.

### Nightly check

- A night checks its share of the `offloaded` rows (the oldest `last_check_ts` first, never checked first, ceil(rows / 30), so each row gets one full STAT a month; `weekly.ROTATION_DAYS`). After missed nights it takes up to 3 shares (`CATCH_UP`) until the rows older than the rotation are done. A share that is done is a finished run. STAT every segment of each row's `nzb_path`. All found: set `last_check_ts` and `last_stat_ok_ts`. Any missing: flag a promote at once. Unknown (provider or network trouble): set `last_check_ts` only, and not even that when a provider could not be asked for the row (it stays at the front for the next night); alert when `last_stat_ok_ts` is older than 45 days (`STALE_DAYS`: the rotation and slack; it also covers rows not in tonight's share). Rows still `promoting` are checked too: a promote that keeps retrying gone chunks must end as lost, see "Lost files and automatic re-download".
- An indexer that fails or answers partly makes the restore-path check "unchecked", never "no restore path". Unchecked never triggers a promote.
- Twin: a stored `twin_nzb_path` is STATed on both providers like the restore NZB. Once an article is gone (or the archived file is), weekly clears `twin_nzb_path` and `twin_remote_path` and logs a `twin_lost` event; a lost twin alone flags nothing. The report counts the files with a twin and the twins lost.
- Restore path: a stored `nzb_path2` is STATed on both providers, and nothing is asked of an indexer while it is live and disjoint from `nzb_path` (weekly checks that locally; `nzb_path2` equal to or overlapping `nzb_path` is never OK). A STAT that fails for a reason other than a provider being unreachable (a disk fault reading the file, say) is "unchecked": it never clears `nzb_path2`. Only an NZB that is not valid or has lost articles is dead. When it is missing, not disjoint, or has lost articles, weekly searches, verifies a candidate by message-id and STAT, and stores it as `nzb_path2`. A candidate that overlaps the dead `nzb_path2` or `nzb_path` never counts. If nothing new and live turns up, weekly flags the loss (alert, event and promote flag) and clears `nzb_path2`; it never reports "OK". When the stored one is known dead but the search for a replacement was incomplete, weekly keeps the path, raises an alert and logs a `restore_nzb_lost` event with `unsure`, and reports the row as unchecked, never OK.

#### Indexer etiquette (paid indexers ban for abuse)

All of it lives in the client, which the runner keeps for weeks, so the caller never resets anything. Budgets are rolling 24-hour windows per indexer.

| Env | Default | Meaning |
|---|---|---|
| `NEWZNAB_SEARCH_BUDGET` | 30 | searches per indexer per 24 hours |
| `NEWZNAB_GRAB_BUDGET` | 10 | NZB grabs per indexer per 24 hours |
| `NEWZNAB_MIN_INTERVAL_S` | 2 | least seconds between two requests to one indexer |
| `NEWZNAB_GRAB_INTERVAL` | 1 | least seconds between two NZB grabs |

An indexer is dropped for the rest of the window after 3 errors in a row, and at once on a 429 or a newznab limit error (`<error code="429|500|501">`, also when it comes back as the answer to a grab). It is left alone for the `Retry-After` time, given in seconds or as an HTTP date and not capped; a missing or unreadable value means the whole window. A grab counts as a success only once the bytes are an NZB.

`NewznabClient(state_path=...)` keeps the request times, the error counts and the drops in a JSON file (written atomically), so a restart or redeploy of the runner does not reset the budgets. Without a path they live in memory only. A file that cannot be read is ignored. A spent budget or a dropped indexer makes a check unchecked, never failed.

The state file is shared by every client and process that names it: each write takes an `fcntl` lock on `<state_path>.lock`, reloads the file, changes it and writes it back before the lock is let go, so two writers keep one budget. Reads (`is_bad`, `attempt_info`, so `oldest_first` over many rows) use the copy in memory and reload only when the file's mtime, size or inode changed. Times read from the file are clamped to now, and a drop whose save time lies in the future keeps the time that was left counted from now, so a wall clock that went back cannot block an indexer for days. The file also holds the release ids found to have no NZB and the per-row qualify record (see Qualify).

A failure of one item is not the indexer's: a grab answered with newznab code 300 ("no such item"), a 404 or 410, or a body that is no NZB. It does not count toward the 3 errors; the release id (the guid, else a hash of the link) gets a strike. A body that is no NZB may be a maintenance page, so a release is called bad (not grabbed again) only after such answers on two different nights (at least 12 hours apart). A bad mark expires 7 days after its last strike, and a valid NZB clears it at once. When one indexer answers with non-NZB bodies for 4 different releases within an hour without giving one NZB, the indexer is the problem: those strikes are taken back, the indexer is dropped through the usual 24-hour backoff, and the grab raises `IndexerDropped` (so the row is `nzb_unsure`). Transport errors, 5xx and other error codes count as before. When a search finds every indexer dropped, out of budget or rate limited, the client raises `IndexersUnavailable` (a `NewznabError`). API keys never appear in a repr, log line or exception, and the release link (which holds the key) is never used as the guid.
- Each row's result is written as soon as it is known, through `update_if(..., expect_state="offloaded")`. A row the runner changed during the run is left alone.
- Read-back: each row of the night's share has one random 4 MiB chunk of the middle read through WebDAV and checked against its chunk list (`ops.recheck_chunk_verdict`). A wrong chunk is read again after the pauses `qualify.HASH_FAULT_PAUSES` (the remote can serve wrong bytes for a while); right the second time was a fluke. Wrong every time is a loss: a `readback_wrong` event, the row is flagged for promotion and handed on like a piece that is gone (the night's swap, or the re-download flow). Unknown (no answer) is no verdict and no alarm; a row with no chunk list yet is skipped and counted in the report with the bytes read. There is no whole-file monthly read any more; `TIERING_QUALIFY_FULL_READ` (qualify's own read) is separate.
- The report lists `offloaded` rows and every `failed` row with its `restore_note` and restore path.

### RemoteReader

```python
class RemoteReader(Protocol):
    def read_range(self, remote_path: str, offset: int, length: int) -> bytes: ...
```

### hotset.py API

```python
@dataclass(frozen=True)
class Cfg: new_days=30; idle_days=60; near_end_eps=3; keep_4k=False; max_stream_kbps=0; never_sections=("Adult",)
@dataclass(frozen=True)
class Action: kind: str  # "promote" | "demote"
              rating_key: str; reason: str; priority: int  # 0 = now (live session)
desired_whole(items, plays, sessions, on_deck, synced_rks, now, cfg) -> dict[str, tuple[str, float]]
plan_actions(desired, offloaded_rks, whole_rks, now) -> list[Action]
```

The inputs are plain dicts shaped like Plex's JSON: `ratingKey`, `grandparentRatingKey`, `parentIndex`, `index`, `addedAt` and `viewedAt`.

### Offload order (crash-safe, `L` is never missing)

1. Check the preconditions:
   - `qualify` passed, the gate says "free", nlink is 1, and the hot set does not want the file;
   - `TIERING_APPLY=1`, otherwise this is a dry run.
2. Hardlink `L` to the stub path.
3. In one read of the stub, hash it with SHA-256 and build the chunk list. Stop if the hash differs from the row's `sha256`. Then write the chunk list, then the manifest. The stub is still whole.
4. Create the symlink at `L.tierfs-tmp`, then `rename` it over `L`. This is atomic.
5. Wait until no process holds the old inode open. Check `/proc/*/fd`, with a timeout.
6. Punch holes in the stub, restore its mtime, and check head and tail against `head_b3` and `tail_b3`.
7. Set `state=offloaded`.

### Promote order

1. Read the middle through `RemoteReader`.
   - **Width:** while someone watches the file (`urgent()` is true), up to `TIERING_PROMOTE_STREAM_FETCHES` (default 6, at most 32) chunks are fetched at once, in cursor order. Otherwise one at a time, and `pause()` is called before each chunk; it blocks while a promote someone watches is running. A promote turns wide as soon as its file is watched. Chunks are written and listed only by the promote's own thread, in the order they finish; the fill file is a set, so the order of its lines does not matter.
   - **Order:** start at the chunk that holds the newest `want` offset for this id and go to the end of the middle, then continue from the start of the middle. A newer `want` outside the next 64 MiB moves the cursor there. Chunks already written are skipped. With no `want`, start at the start of the middle.
   - **Each chunk:**
     - check it against the chunk list;
     - `pwrite` it into the stub's hole and `fdatasync`;
     - then append its start offset as one decimal line to `${TIERFS_MANIFESTS}/<id>.fill` and flush.
   - **Resume:** a resumed promote trusts the chunks the fill file already lists.
   - **Stub ends:** before the fill, the stub's head and tail are hashed against the manifest's `head_b3` and `tail_b3`. On a mismatch (bad sector, filesystem repair) both are rebuilt from the remote with restub's build, the fill file is dropped (the rebuilt stub has no middle) and the promote goes on. If the remote is down the promote waits; if the ends cannot be rebuilt from it (a wrong size, a moved mapping) `promote_stub_unrepairable` is alerted and the promote is tried again; after 3 such tries in a row the row is `failed` (`stub damaged`). The damage is local, so this reason never starts the lost-file flow, as `remote unreadable` would.
   - **API:** `ops.promote(..., want=None, urgent=None, pause=None)`. `want()` returns the newest wanted offset for this id, or None; `urgent()` says someone watches the file; `pause()` blocks while another, watched promote runs. The runner passes all three; promote calls them before each chunk.
   - **Two copies:** a row with a twin has two copies to read from, the upload first. A chunk the first copy fails (fetch errors for `TIERING_PROMOTE_SWITCH_S`, default 20, a short read, or a BLAKE3 mismatch that persists after the re-reads at 2, 10 and 30 s, `MISMATCH_PAUSES`, cut short at the copy's own time budget) is read from the other, and the failed copy goes to the back for the rest of the promote, so later chunks start on the one that works. Every chunk is checked against the chunk list whichever copy it came from. While someone watches the file, a chunk still out after `TIERING_PROMOTE_HEDGE_S` (default 10) is asked of the other copy too and the first checked answer is kept. The errors below are those of the last copy tried.
   - **Errors:**
     - a fetch error is retried with backoff for up to `TIERING_PROMOTE_RETRY_S` (default 600) per chunk. When that time is spent the promote stops but stays resumable (`state=promoting`), and a `failed <offset>` line is appended to the fill file so a waiting player gets EIO now instead of after `TIERFS_WAIT_S`. The line stays 1.5 s (`FAILED_HOLD_S`, tierfs looks every 0.2 s at most) and is then taken off, because tierfs sends no `want` while a failed line stands and a later read would otherwise fail at once and never ask for the file;
     - a write error on the local stub or fill file (disk full, I/O error) is not the reader's: the promote stops but stays resumable (`state=promoting`), is not counted as a read error, and the alert `promote_disk_full` (ENOSPC, EDQUOT, or, checked before the fill, less free space than the unfilled chunks plus a margin: the restore's 1 GiB, or 1% of the volume when that is smaller) or `promote_write_error` is raised;
     - a BLAKE3 mismatch on two fetches stops the promote at once: append `failed <offset>` and set `state=failed`, as in step 2. Fetches still in flight are told to stop and are not waited for.
2. Hash the whole stub with SHA-256. If it does not match the manifest, stop: set `state=failed`, keep the symlink, and alert. Nothing is swapped.
3. Restore the stub's mtime.
4. Link the stub to `L.tierfs-tmp`, then `rename` it over `L`.
5. Unlink the stub path, remove the manifest, the chunk list and the fill file, and set `state=whole`. If `L` is gone or no longer the stub's inode by then (an arr upgraded or deleted it after step 4 was recorded), the stub is not unlinked: the row becomes `failed` with `restore_note="L replaced"` and `takeover_orphan` is logged, so the orphan cleanup handles the stub.

### Restore path (`ops.restore_from_path`)

**Scope.** This is the non-live "bring it back" path: the file ends up whole on local disk. A *live* switch (a player is watching) does not use it, because it needs a full local copy before anything moves; see "Live substitute" under "Live release switch".

For a row in `offloaded`, or `failed` with its stub still there, that has `nzb_path2` (the different release found by qualify). It brings the file back as that release, not the offloaded one. The runner has no new state (the CHECK constraint stays); progress is `step` 101 to 104 plus a kv marker `restore:<id>` (import result, offset copied, name, inode of the temp file). Promote ignores `step` outside `promoting`, so the two do not interfere. A per-id lock `<id>.restore` stops two restores of one row; the swap takes the normal id lock.

1. **Import** (step 101): `nzb_path2` goes through AltMount (`ImportClient.import_nzb`), the media file is found. The target name is chosen now (see below); a name that already exists beside `L` stops the restore before any copy.
2. **Copy** (102): the WebDAV reader copies it into `<L>.restore-tmp`, in `L`'s directory (same file system, so the final rename is atomic). Free space is checked first. The temp file is fsynced and its offset noted every 128 MiB. A transient read error keeps the temp file and the call resumes from the noted offset next time.
3. **Verify** (103): size equals the remote's; no run of 64 KiB or more of zero bytes (AltMount answers 206 with zeros for a segment it could not fetch); the SHA-256 of the local copy equals the SHA-256 of a second, independent full read of the remote, and the remote size has not changed.
4. **Swap** (104): same name: one `RENAME_EXCHANGE` of the temp file and `L`; the symlink that comes out is checked to be ours before it is unlinked (if an arr file appeared meanwhile it is exchanged back and nothing is lost). New name: hard link to the new name, unlink the temp name, unlink the symlink `L` (only if it is still our symlink). Every sub-step is idempotent, so a resume after a crash finishes or finds it done.
5. **Final row**: `state=failed`, `restore_note="restored from the restore path"`, `step=0`, event `restore_done`. The stub, manifest, chunk list and fill file stay.

Name: by default the restored file keeps `L`'s base name with the restore file's extension, so the arr's naming and Plex's path for the item stay as they were. `keep_name=False` (`--release-name`) uses the restore release's own file name.

Any failure before the swap leaves `L`, the stub and the row as they were: the temp file is dropped (except after a transient read error), the kv marker is cleared and `step` goes back to its old value; event `restore_failed`. Nothing is overwritten or deleted that the restore did not create. Events: `restore_start`, `restore_done`, `restore_failed`, `restore_notify`.

**Triggers.** `python -m offload.runner --restore <id>` for one row (a dry run unless `TIERING_APPLY=1`). The runner calls it by itself after a `bad_chunk` or a `promote_short_remote`, and for a lost row once the loss is confirmed (whatever `TIERING_AUTO_RESTORE` says: the flag only covers a bad chunk of a working row), once per id and process. A failed row whose `L` is gone (a lost row after its arr file was deleted) can be restored too: the new file is hard-linked in place with nothing to exchange.

**After the swap** `notify.py` asks Radarr (`RescanMovie`) or Sonarr (`RescanSeries`) to rescan, using the arr item that owns the folder (else a unique imdb/tvdb id match), through `register.ArrClient.post`; then a Plex partial scan of the folder (`plex_watch.scan_path`) if `PLEX_URL` and `PLEX_TOKEN` are set, else it is skipped and the `restore_notify` event says so. Keys and tokens go in headers, never in a URL. A notify failure never fails the restore.

**Arr and Plex scans wait for the stack.** Every arr command and Plex scan waits for tierfs's `/healthz` AND AltMount's WebDAV (`TIERING_NOTIFY_HEALTH_WAIT_S`, default 60 s of real time). Unhealthy, the command (`RescanMovie` for one movie, `RescanSeries` for one series, the narrowest disk rescan the arr has) and the Plex folder are deferred and kept in the state db (kv `notify_pending`), so a CLI process that exits loses nothing; the runner retries them every pass, before it reads Plex. A deferred command is kept under the arr's name and the salted hash of its API key, so a command left by another process still finds its arr after the URL was spelled another way. The store is read and written in one write transaction (`BEGIN IMMEDIATE`), so the runner and a `--restore` beside it never lose each other's entry. A deferred item older than a day is dropped, healthy or not (an arr no longer configured, or a post that keeps failing, is not tried forever).

**The arrs' own refresh (`arr_guard.py`).** Radarr and Sonarr refresh each item on a timer and by default rescan its folder afterwards; with tierfs or AltMount down that sees dangling links and drops the file records (MissingFromDisk). While the stack is unhealthy and offloaded links may exist (a row offloading, offloaded, promoting or failed with a library path), arr_guard sets each arr's "Rescan after refresh" (`rescanAfterRefresh`, `/api/v3/config/mediamanagement`) to `never`, and puts the owner's value back once the stack has been healthy on two checks in a row spanning at least two minutes (the streak is kept in the state db). Without offloaded links (a fresh install, a dry run) it never changes an arr. It runs on the runner's own timer (`TIERING_ARR_GUARD_S`, default 15 s, apart from the passes, so a long pass never delays the hold), at the start of every pass (also a dry run and each `--once`), on a clean stop of the runner, and in the supervisor before it starts tierfs: after a power loss, an OOM kill or a SIGKILL nothing held the arrs, and they run their overdue refresh soon after a restart. An arr that does not answer then is tried again every `SUPERVISE_GUARD_RETRY_S` (default 10 s) until tierfs is up. One check runs at a time (a lock file next to the state db). The owner will see "Rescan after refresh: Never" after a stop, a pause or a container start until the stack has been healthy for two minutes. The old value is saved in kv `arr_guard` before the change, under the arr's name (its kind and a hash of its URL, salted with a random value kept in the db, kv `arr_salt`) together with a salted hash of its API key; an unhealthy check sets `never` again if a first change failed or the process died between the record and the change. A record is never dropped while its arr may show `never`: when no configured arr has its URL, the one arr of the same kind with its API key takes it over (the URL was spelled another way); otherwise it is kept, the runner raises an `arr_guard_unmatched` alert (once per process) and the value is put back when the arr is configured again. The owner can instead set the value back by hand and run `python -m offload.arr_guard --forget NAME` (`--list` shows the records). A value the owner changed meanwhile is left alone. Results are logged by the arr's salted name, never its URL or key, and only when they change. Limit: after a power loss, arrs that start well before the tiering container can refresh before the supervisor holds them; start the tiering container first (`depends_on`), or before the arrs.

**What a player sees.** A player that has the old file open reads it through tierfs (`L` was a symlink to the mount). The restore does not unmount, delete, truncate or invalidate the stub, manifest, chunk list or fill file, and unlinking the symlink does not affect an open handle: the current play carries on with the old release until it stops. The orphan cleanup removes the stub and manifest only after `TIERING_ORPHAN_GRACE_DAYS` and only when nothing holds the stub open. The next play opens the path again and gets the new file. With the default name the path is unchanged, so Plex sees the same item whose file changed (new size, new mtime) and re-analyzes it on the rescan; with a new name Plex sees the old path vanish and a new one appear. Open question the test is meant to answer: whether Plex keeps watch state and the item identity across the swap, and whether the arr rescan notices a same-path file change.

**Cleanup.** The orphan cleanup also takes `failed` rows with this note. After removing the stub it sets the note to "orphan cleaned" and clears `lib_path` (as for every orphan clean), so register (which skips a path that belongs to a non-`whole` row) can add the new file as a `whole` row.

Known limits: a hard failure after the new-name hard link was made can leave the new file beside `L` (never overwritten on retry); a crash during the copy resumes only from the last noted offset (the bytes after it are rewritten).

### Lost files and automatic re-download

A row is **lost** when its exact file cannot be rebuilt from any copy:

- (a) a promote ends `state=failed` because of BLAKE3 mismatches on every copy (a tierfs `bad_chunk` first only flags that promote, see Runner), or
- (b) the nightly check finds an `nzb_path` article missing on EVERY provider with no live twin, confirmed by STATing the missing ids once more. A promote stuck retrying gone chunks therefore ends as lost too: the check covers `promoting` rows, and a confirmed row whose promote is still running waits in `kv['lost_pending']`, gets no new promote and is acted on once the promote stops.

There is no new state. A lost row is `failed` with a `restore_note` starting `lost:` (`lost: re-download pending`, then `lost: re-download requested`, then `lost: re-downloaded`).

`TIERING_AUTO_REDOWNLOAD` (default 1) turns it on, and only with `TIERING_APPLY`. Off: the alert `lost_file` only. Marking a row lost changes nothing but its note. Guards, all of which end in "do nothing and say why":

- **independent confirmation** (`lostcheck.py`): AltMount's 404 for the import is not a lost file, the stored NZB is imported again; then every article of the exact NZB is STATed on every provider (a provider that cannot be asked is "unsure", never "gone"); articles are judged one by one, not provider by provider: only those missing on every provider count (AltMount reads each article from whichever provider has it) and they are STATed again before they are believed; with every article somewhere, the failed chunk is read again. The full STAT is not repeated every pass: the second look is not asked before it is due, and with no night to delete on it is asked once a day. "Readable" sends the row back to `offloaded` (L put back if missing); "gone" is recorded with a time, and only a second "gone" at least `TIERING_LOST_CONFIRM_DELAY_S` (default 3600) later lets anything change. No wired check means nothing is ever deleted;
- never on a night when any provider was unknown or unreachable, or AltMount did not answer (the confirming and restoring steps need no night; a delete needs the day the nightly check passed these guards, checked again each pass);
- a row with a restore path is handed to the restore (whatever `TIERING_AUTO_RESTORE` says), which verifies the new file before it swaps it in; the arr file and L are not touched and the row is not counted toward `mass_loss`. A try that failed hands the confirmed row to the next guards (the arr) until its back-off (an hour) ends, so a confirmed loss is not left missing while the restore waits; the restore is tried again after that if the arr did not act. A restore that failed for good (3 tries, or the restore NZB's articles are missing) leaves the row to the next guards for good;
- a lost row whose L is missing asks the arr first: a file for the title under another name, or no item for it, lets the row go (`lost: the arr already has another file`, `lost: no arr item`) with nothing restored; a confirmed row that no arr item holds is let go the same way after 5 tries, with one alert;
- the arr item found by path must carry the same imdb id (movie) or tvdb id, season and episode (episode) as the row, both sides present;
- the arr must offer a release with `rejected` false that is not the dead one (guid, or title against `release_name`), for every episode of the item; otherwise `lost_no_way_back` and nothing is deleted;
- at most `TIERING_REDOWNLOAD_MAX_PER_NIGHT` (default 3) rows per night; if more rows than that are lost, act on none and raise the alert `mass_loss` (event `mass_loss` per row, once a day);
- right before the delete the id lock (`ops._id_lock`, shared with promote and restore) is taken, nobody is watching and no promote or demote runs, and `L` is still the symlink into the tierfs mount for this row's id (or missing).

The intent (`kv redownloads`, `deleted: false`, and the detached L's link) is written before the delete and the row is flipped to `failed` only after it. A pass that finds an intent asks the arr whether the file record is gone: gone means go on to the search, still there means roll back (L put back).

Action: find the arr item for `lib_path` (Radarr movie file, or Sonarr episode file across all configured Sonarr instances, using `TIERING_ARR_PATH_MAP`), delete the arr file record (`DELETE /api/v3/moviefile/{id}` or `/api/v3/episodefile/{id}`), set the item monitored if it was not (only that item; event `redownload_monitored`), and start a search (`POST /api/v3/command`: `MoviesSearch` with `movieIds`, `EpisodeSearch` with `episodeIds`). Events and alerts: `redownload_requested`, `redownload_done`, `redownload_stalled`, `mass_loss`. A row with no new file after 3 days is searched again; after 3 searches the alert `redownload_stalled` is raised once. Register treats a real file at a lost row's path as a normal new `whole` row and releases the old row's path (event `lost_path_released`). The nightly report has a "Lost files" section listing these rows by id.

Not handled: the stub and manifest of a lost row stay; an arr recycle bin may keep the dead symlink. A permanent "short remote" promote failure is a lost row like any other (restore path first). A lost row whose L is missing is marked lost again by the pass and handled the same way. The lost pass runs in its own thread, because confirming reads Usenet.

### Restub (rebuild a lost stub from the remote)

After a data loss the stub, and with it `L` (same disk), can be gone while the database, manifest and chunk list survive. The stub holds only the head and the tail, and the manifest has `head_b3` and `tail_b3`, so it is rebuilt from two ranged reads of the remote through the same `RemoteReader` promote uses. The release is not downloaded again and not offloaded again. `restub.py`, run as `python -m offload.restub` or `python -m offload.runner restub`.

- **Finds:** rows in `state=offloaded` whose stub is missing, has the wrong size, or whose head or tail hash differs from the manifest, and rows whose `L` is missing. The stub check reads the stub's head and tail from local disk.
- **Rebuilds:** a sparse temp file of the full size next to the stub, the tail and then the head read in 8 MiB pieces and checked against `tail_b3` and `head_b3`, mtime set to the original, fsync, then rename onto `stub_path` and a directory fsync. The middle stays a hole. Only then `L` is restored the way demote leaves it: a symlink to `${TIERFS_MOUNT}/<id><ext>`, made with `symlink(2)`, which fails rather than replace anything that appeared since the check. The stub is always first, so `L` never points at nothing tierfs cannot serve. A twin copy is tried when the first fails to verify. Each range gets two fetches per copy.
- **Needs:** the manifest and a chunk list that matches `chunks_b3`, and the manifest's size, lengths and hashes equal to the row's. A row without them is reported (`no_manifest`) and not rebuilt. Promote cannot check the middle without the chunk list either.
- **Refuses** (the file is left as it is, reported under `refused`): `TIERING_APPLY` unset on `--apply`; the remote down (a one-byte read fails to connect, or refuses the login) before anything is written; a stub root that is missing (never created), not one of `TIERFS_STUB_ROOTS`, not a real file system, or on another disk than the library folder; a library path that is not on exactly one disk (when `L` is gone, the folder on the stub's disk decides); a regular file or a foreign symlink at `L` (a new import, or a whole copy); anything but a regular file at the stub path; a row another operation holds the per-id lock on.
- **Unreadable head or tail** (hash mismatch after both fetches, a short answer or a status error through the retry budget `TIERING_RESTUB_RETRY_S`, default 60 per piece): the row goes to `state=failed` with a `restore_note`, a `restub_unreadable` alert is appended to `TIERING_ALERTS`, the temp file is removed, and nothing is left at the stub path or at `L`. A remote that goes away mid-run stops the run instead and leaves the row `offloaded`, so a rerun resumes.
- **Dry run by default.** `--apply` (with `TIERING_APPLY=1`) writes. `--cap N` (default `TIERING_RESTUB_CAP`, 10) rebuilds at most N files per run; the rest are `deferred`. The state stays `offloaded` throughout, so a rerun is idempotent: a repaired file is `ok`, a stale temp from a killed run is removed first, and a crash between the stub and `L` is finished by the next run without touching the remote. A `failed` row is not retried; set it back to `offloaded` once the articles are back.
- **Events:** `restubbed` on success. Exit code 0 when nothing failed or was refused.

## Runner (`runner.py`)

Swaps are automatic. One long-running process applies the hot set.

- **Each pass (every 60 s):**
  - read Plex sessions, play history back to `now - idle_days`, on deck, in progress and the tierfs events;
  - compute `desired_whole`, then `plan_actions`.
- **Wanted promotes start within 1 s:**
  - The runner follows `${TIERFS_EVENTS}` all the time, not only on each pass.
  - The first `want` for an id starts that file's promote within 1 s. It goes ahead of every other promote and outside `TIERING_PROMOTE_CONCURRENCY`, so a wanted promote never waits in the queue.
  - Later `want`s for the same id go to the running promote and move its cursor.
  - A `want` for a row that is neither `offloaded` nor `promoting` is ignored.
  - A live Plex session on an `offloaded` or `promoting` row is a `want` too, seen on each pass.
- **Watched files go first, at full speed:**
  - A `want` or a live session marks the file watched for 10 minutes (`WATCHED_TTL`).
  - Its promote fetches several chunks at once (see **Promote order**).
  - Every promote nobody watches pauses before its next chunk while a watched one runs, and goes on when it ends. The demote worker pauses the same way before each file.
  - A `want` ignores the retry backoff, because a player is waiting. Wanted attempts on one id are at least 60 s apart (kept in `kv['want_last']`). A row in `state=failed` (for example after two BLAKE3 mismatches) is not retried by a `want`; the fill file's `failed` line already gives the player EIO.
- **Other promotes run at once:**
  - wanted promotes first, then weekly-flagged rows, then a live session's season in episode order, then everything else;
  - at most `TIERING_PROMOTE_CONCURRENCY` (default 2) at a time, not counting wanted promotes.
- **Play history is checked, never trusted blindly:**
  - The runner keeps its own record of the last play of every rating key, so a wiped Plex history cannot make a played file look idle.
  - It also refuses tonight's demotes (alert `history_shrunk`) when Plex's history is much shorter than it should be. "Should be" is the plays it saw last pass (`kv['history_times']`) that are still inside the idle window now, because the window slides and a play that ages out is not a lost play. The check trips when the history holds under 80% of those.
  - Reset after a deliberate purge: `DELETE FROM kv WHERE key IN ('history_count', 'history_times')`.
- **Weekly check:**
  - The runner calls `weekly.run_weekly` at the start of the demote window when `kv['weekly_last_ts']` (the START time of the last run, kept under the old name) is `TIERING_CHECK_EVERY_H` (default 24) hours old, with a little slack so a run that starts minutes later each night is not skipped, and on start-up when it is.
  - Time budget `TIERING_CHECK_MAX_H` (default 4): once it is spent the check starts no new row, writes its report and stops. Rows are taken oldest `last_check_ts` first, so the rows of the share not reached go first the next night (cursor, informational: `kv['weekly_cursor']`; `unreached` is only what the budget cut off from tonight's share). Unreached rows keep their old `last_stat_ok_ts` and still raise the 45-day alert. The default budget equals the 4 hour demote window, so while the check runs demotes can still wait for it.
  - Demotes run alongside the check while it has found nothing wrong. Once it flags a row, cannot ask a provider, or finds a full-read hash mismatch, demotes wait until it is done. A check that cannot report trouble (no `on_trouble`) keeps the old rule: demotes wait until it is done.
  - If the check fails, the runner alerts `weekly_failed` and retries after an hour. Demotes stay blocked until a check succeeds.
  - Flags come only from `weekly_flag` events (`detail.reasons`), read after the cursor `kv['weekly_flag_cursor']`. They never come from `restore_note`, which the next good week overwrites.
  - Backup top-up (`backups.fill`, after the rows): at most 40% of a day's NZB grabs and searches (the configured `NEWZNAB_GRAB_BUDGET` and `NEWZNAB_SEARCH_BUDGET`, summed over the indexers) and, counting 2 grabs and 4 searches a file, `min(grabs / 2, searches / 4)` files a night. At the defaults (10, 30) that is 2 files; at 100 and 500 it is 20 files, so a list of 3 takes about 23 nights for 450 files and about 530 for 10,600 when one search fills a list (a file that comes back short is searched again after 3 days).
  - Lost-pieces log: `lost_pieces.md` beside the report, built from the events (`offload/lostlog.py`), also for past losses; one line per loss (when, title and release, upload age, providers, pieces and where, how found, what was done, how it ended) and totals by month, provider, upload age and release group. Test rows are listed apart. The report carries a one-line summary. No alert.
  - A flagged row is promoted whether or not the hot set wants it. Its flag is cleared only when its promote finishes.
- **Qualify results:**
  - `nzb_unsure` (a partial search, a spent budget, or every indexer erroring) means "try later". The file stays whole and nothing is recorded. When it came from the exact-NZB step (and is not `grab_failed`, which counts the row's own failed nights), the row is tried again `UNSURE_RETRY` (45 minutes) later the same night, up to `UNSURE_TRIES` (3) qualifies a night; after that, or for any other `_unsure`, it is tried the next night. Each such answer also pauses the night's other demotes for `UNSURE_RETRY`, never longer; requested rows wait only for their own.
  - `import_unsure` (AltMount did not answer the import: connection refused, a 5xx, bad JSON, or a failed history slot whose message is AltMount's own trouble: a provider, a connection, a timeout) is retried the same way. Not finishing in time stays `import_failed`. When AltMount still does not answer on a row's last try of the night, the runner alerts `altmount_unreachable`, once a night.
  - `altmount_suspect`: AltMount answered that the import of an exact upload failed after our own checks passed. AltMount-only evidence is not proof the release is bad, so qualify strikes nothing and sends one NZB per qualify (no second import). The failed slot's message is kept as one word (`import_fail`: `rar_unreadable`, `passworded`, `missing_articles`, `no_media`, `other`; file and release names are removed before it is read, archive wording wins over transport wording, and EOF counts as transport only beside a connection). The row is not tried again that night. When the night is over the runner records one doubt for each such upload (`Deps.doubt`, `qualify.doubt_uploads`); a doubt on a second night strikes the upload for 7 days, and the next listing gets its turn the night after. A night with `altmount_suspect` on 3 rows or more (`SUSPECT_ALERT_ROWS`) is an AltMount incident: the alert `altmount_suspect` goes out once and no doubt is recorded for any row of that night. A loose guess AltMount cannot import is still struck at once (`import_failed`).
  - Only `no_exact_nzb` means it is not on usenet.
  - The runner keeps one `NewznabClient` for its whole life, built with `state_path=${TIERING_NEWZNAB_STATE}` (default `newznab_state.json` next to `TIERING_DB`), so budgets survive restarts.
- **Demotes run only at night:**
  - only inside `TIERING_DEMOTE_WINDOW` (default `02:00-06:00`, local time);
  - only files that pass `qualify` that night, with the glacier gate "free" and nlink 1;
  - the gate and nlink are looked at again right after `qualify` and before the offload starts, because `qualify` reads the whole file and takes minutes: a torrent that began to seed it meanwhile keeps it whole;
  - capped by `TIERING_DEMOTE_GB_PER_NIGHT` (default 200): the bytes offloaded tonight, plus the size of every file whose whole upload a qualify read back (`TIERING_QUALIFY_FULL_READ=1`), whatever the verdict, each file once. A qualify that ends at the PAR2 proof or before it counts nothing until its file is offloaded. `qualify` searches the indexers (step 5's search, kept for step 5) before step 3 reads anything, so indexers that cannot answer cost no read; an indexer-caused unsure result pauses the other demotes (the retry delay, or the rest of the night after the last try);
  - whole-file remote reads are also counted in one rolling 20 hour counter in the state DB (`TIERING_MAX_BG_READS`, default no cap, `offload/bgreads.py`): qualify step 3's full read (not a PAR2 proof), a substitute's hash build take from it first and are skipped when it is spent; promote and restore are only counted, never refused;
  - no demotes on a night when any promote is queued or any hash check has failed;
  - no new demote and no swap from the swap queue while the box's mover or the glacier mover runs, a paused one too, but none that began over 6 hours ago: a stuck restore or a parity check can keep a mover paused for days (`ops.mover_running` reads the host's process list, so the container needs `pid: host`); the file in hand finishes, and requested rows, promotes and playback do not wait;
  - optionally only the files in `TIERING_ONLY_PATHS` (see **Config from env**).
- **A `bad_chunk` event:** the row is NOT failed at once (unless `TIERING_AUTO_RESTORE=1`: then it is failed and restored from the restore path, see "Restore path"). The runner flags a promote for that row (first in line, whether or not the hot set wants the file), keeps the `bad_chunk` event and alert, and notes it in `restore_note`. The promote verifies every chunk against the BLAKE3 list and uses failover and the twin as always: the bad chunk may be a one-off, and a good copy may exist. Only when the promote ends `failed` (a mismatch on every copy) is the exact file lost, and it goes through the automatic re-download.
- **Reconcile each pass:** if `L` is no longer the symlink a row expects (an arr upgrade or delete replaced it), stop managing that row. Set `state=failed` with `restore_note="L replaced"`. The stub and the manifest stay for the weekly report during the grace period `TIERING_ORPHAN_GRACE_DAYS` (default 7; 0 turns the cleanup off).
- **Orphan cleanup (later passes):** a row with `state=failed`, `restore_note="L replaced"` and a `updated_ts` (the time it was marked) older than the grace period loses its stub, its manifest, chunk list and fill file, and gets `restore_note="orphan cleaned"` so it is never handled again, and its `lib_path` is cleared so register can take the new file at that path. Event `orphan_stub_removed` (id, size); one `orphan_stubs_removed` alert per pass with the count and bytes freed. It happens only when ALL hold, else everything stays and one line per id says why:
  - the stub path is exactly `<one of TIERFS_STUB_ROOTS>/<id><ext>`, a regular file with link count 1;
  - the manifest's `stub_path` is that path;
  - no `L` on any disk is a symlink into tierfs for this id (checked again right before the delete);
  - no process, tierfs included, holds the stub open (`ops.scan_open_holders` with nothing ignored; "not clear" or no check means keep).

  Dry run only logs. `L` and the library are never touched. Anything that rewrites a failed row's `updated_ts` restarts its grace period.
- **Config from env:**
  - `TIERING_MAX_STREAM_KBPS` gives `Cfg.max_stream_kbps`; `TIERING_KEEP_4K` gives `Cfg.keep_4k`;
  - `TIERING_NEVER_SECTIONS` is a comma list (default `Adult`).
  - `TIERING_ONLY_PATHS` (required) is the demote allowlist, for a first live test on one file:
    - comma- or newline-separated library paths, exactly as the runner stores them (the share path, after `TIERING_PATH_MAP` mapping); a value starting with `@` names a file with one path per line. `#` lines and blank lines are ignored. Each path is stripped and loses a trailing slash;
    - only a row whose `lib_path` is listed may be demoted. Any other row is dropped from the demote plan before the disk path, `qualify` or any remote or indexer call, and `_demote_inner` checks again before `qualify`. A half-done offload of an unlisted row is not resumed;
    - promotes, reconcile, the weekly check, wants and the idle clocks are untouched: the allowlist never blocks a promote;
    - matching is exact: no globs, no prefixes, so a typo cannot widen it. The value `all` means no allowlist; unset or blank is an error and the runner demotes nothing (fail closed; the compose file also refuses to start). An unreadable `@` file, or a value or file with no paths (only commas or `#` lines), never stops the start (a runner that does not start promotes nothing, and a viewer of an offloaded file gets a read error): the runner starts with every demote refused, a value like an unset one, an `@` file until a pass reads paths from it. An `@` file is read again at the start of each pass; if it is unreadable or holds no paths then, that pass demotes nothing (a warning with no paths, never an open allowlist), and the next pass tries again;
    - at start the runner logs the number of paths (never the paths) and, when some match no row, one warning with that count. In a dry run each skipped demote is logged at debug level and the count at info level.
- **Safety:**
  - dry run unless `TIERING_APPLY=1`, in which case it logs each planned action and changes nothing;
  - one instance at a time (a lock file next to `TIERING_DB`);
  - a heartbeat plus `/healthz` on localhost.

## Safety

- Dry run is the default everywhere. Nothing changes a file unless `TIERING_APPLY=1` is set.
- No code path deletes media, with one exception: the automatic re-download (below) deletes the arr's file record for a lost file, and only after checking that `L` is still the symlink into the tierfs mount for that row's id. It never deletes a real media file and never touches a path that is not that symlink. The arr picks the release; nothing here grabs an NZB. The restore path creates and removes only its own temp file and the symlink `L`, see "Restore path". The other unlinks are the stub's extra link, made in step 2 of an offload, a temp symlink, and (after `TIERING_ORPHAN_GRACE_DAYS`) the stub and manifest of a row whose `L` an arr replaced, see "Orphan cleanup" (rows noted "L replaced" or "restored from the restore path"). That one deletes only `<stub root>/<id><ext>` and never `L`.
- The tests run in GitHub Actions or the sandbox, never against the live library.
- No unverified remote byte is ever served or written: tierfs and promote both check every chunk against the chunk list.

### Substitute swap: crash safety, proof and undo (`substitute.py`)

A swap is journaled (one `kv` key per swap, `substitute_swaps:<new id>`; undo, Plex and arr records likewise, so two processes never overwrite each other's record) before anything is made: phase `prepared` (stub, manifest, new row; L untouched) then `linking` (the rows move, then the link). `recover_swaps` runs at every runner pass: a swap that never reached `linking` is rolled back, one that did is rolled forward, every step idempotent. Once L points at the new entry a later failure is never rolled back (that would leave L dangling): the swap is finished, or its journal is kept and recovery tries again (C13). A rollback needs L read and verified as the old entry: when L cannot be read (a disk not mounted yet) or is something else, recovery decides nothing and keeps the journal. L is changed with one atomic `renameat2(RENAME_EXCHANGE)` of a temporary link (`<name>.sub-tmp-<new id>`); what comes out must be the old entry, else it is exchanged back. A stale temporary link is swept in recovery.

What may replace a file (`same_cut`, `probe.parse`): the same run time, the same resolution class (from width and height together, so a cropped scope picture of the same class passes; an unknown size on either side is refused), every sound track of ours matched by one of the same language with at least as many channels and, where ours is lossless (TrueHD, DTS-HD MA, FLAC, PCM), a lossless codec (TrueHD 7.1 is never replaced by AAC 2.0), and subtitles that cover ours. Anything that cannot be read is a difference. A row Plex knows (has a `rating_key`) takes only a release that keeps its file name, because Plex keeps an item, and every user's watch state, by path; `settle_plex` reads the item back to prove the ratingKey and the state, and only if Plex itself gives a new key does it put the owner's state on it (the server token carries the owner's state only) and read that back too.

Background replace (`Runner._replace_one`, `TIERING_AUTO_REPLACE`, default on, only with `TIERING_APPLY`): the same `substitute` runs with nobody watching for (1) a dead remote (a promote that ends with an unobtainable chunk, `promote_short_remote`, a `bad_chunk`), tried before the lost-file flow and the plain auto restore, and (2) a local file whose qualify found no exact NZB (`no_exact_nzb`). A local file is never deleted: the substitute is read whole and hashed first while L still serves the local copy (a failed build changes nothing), then the file is exchanged out of L and kept as `<stub root>/<id>.held`, on the same device. The hold is removed by the runner once the substitute is proven, the arr has taken the new file and `TIERING_ORPHAN_GRACE_DAYS` passed (0 keeps it for good); undo is not possible after that (`substitute_hold_removed`). The replace starts only when Plex says nobody plays the row (`no_session`); a player that cannot be controlled, a failed mapping, a busy or unreadable Plex never starts one. Whatever the trigger (dead remote, `promote_short_remote`, `no_exact_nzb`), `_replace_one` asks Plex itself and starts only on an answer of no session (a session, a busy or unreadable Plex, or no Plex setup starts none and spends no try); a local original is exchanged out of L only while `open_holders` shows no process on it, checked before the fetch and again before linking (`substitute.LOCAL_OPEN`: deferred, no cooldown). A bad chunk with `TIERING_AUTO_RESTORE` off runs the switch only: the promote (failover, the twin) goes first, and the replace follows when it ends unobtainable. One try per row every 6 hours (kv `replace_next`); a failure changes nothing and falls back to what ran before. Alerts: `background_replace`, `background_replace_failed`.

Size (`qualify.size_limit`): our own size plus 5 GB. Releases over it are tried last, the smallest first. A file that is whole still plays, so nothing over the limit is ever taken for it; an offloaded or failed row, which may have no other way back, still takes one as the last resort.

The arr is told (`RescanMovie` or `RescanSeries`) and its own file record is read back (`settle_arr`, `notify.ArrSync.check`: a record at the new path with the new size). The record is asked at every pass and the rescan re-sent at most hourly until it matches, up to 24 hours (`substitute_arr_unsettled`); the original is kept meanwhile. No arr configured, or no arr item owns the path: one event (`substitute_arr_none`), no rescans, nothing held. This is a rescan, not an import or a rename: it reads the arr's record and does not edit it, so the record follows by path and size only and its quality and release name stay the old release's (Radarr and Sonarr behaviour is exercised by fakes only). Plex: the same ratingKey is read back and never written; only a new key with no watch state of its own gets the pre-swap state, then it is read back.

The original's stub and manifest are kept until the substitute's hash build has recorded its sha256 (`original_held`; the orphan grace days start then, `updated_ts` moves at proof). A hash build that gave up is asked again every 12 hours, bounded by the whole-file read budget (U6); a release whose size changed is refused before a read token is taken.

Undo: `TIERING_APPLY=1 python -m offload.runner --undo-substitute <new id>` (the new id is in the `substituted` event) points L back at the original (a local original comes back out of its hold), gives the row back its state and note, and retires the substitute. Without `TIERING_APPLY` it is a dry run. It builds no indexer or AltMount client, so it works with those down; a setting that cannot be read is exit 2.

### Live release switch (`switch_live.py`, `--switch-live <id> [--check]`)

Carries a player that is watching the offloaded file onto another release of it, at the same scene. By hand and automatic are one code path (`Runner._switch`): `--switch-live <id>` is the automatic switch started by a person. Order, chosen so that nothing is ever fetched at switch time and a failure leaves the player where it was:

1. `/status/sessions`: sessions whose part file is the row's library file; per session the player's `machineIdentifier`, `viewOffset` and the item's `ratingKey`.
2. Remote-control probe per player: listed by the server's `/clients` with the `playback` capability, else a proxied `/player/timeline/poll` that the player answers. A player that fails both stays on the old file. If no player passes, nothing is restored.
3. The restore callable (skipped when the row is already restored). Both the by-hand command and the automatic trigger pass the substitute (below), so no full local copy is made. Only when no substitute is configured it is `ops.restore_from_path`, which returns only after the new file is local, size-checked, hole-free and hashed twice. The old stub stays, so the player's open file keeps working.
4. Poll `/library/metadata/<ratingKey>` (2 minutes) until a part with the new file's size shows (the partial scan from notify.py ran). Timeout: no switch.
5. Per player: re-read `viewOffset`, `watch_hold.map_offset` (old file read through tierfs as the `watch-align` background reader, new file from disk) gives the position in the new release; no confident match (or any error) means no switch, never a fall back to the old offset.
6. `playMedia` through the server's player proxy, following python-plexapi (`PlexClient.playMedia`, `sendCommand` with `proxyThroughServer`): `GET /player/playback/playMedia` with header `X-Plex-Target-Client-Identifier` and query `key`, `offset` (ms), `machineIdentifier`, `protocol`/`address`/`port` (the server as the player should reach it), `type=video`, `providerIdentifier`, `containerKey` (a play queue from `POST /playQueues`), `token` (a short-lived delegation token from `/security/token`) and an increasing `commandID`. Afterwards the session is watched for up to 25 s to see the new part; if it does not show, the run warns.

A paused session is switched at once, like a playing one. `TIERING_APPLY` unset or 0: every read-only step runs and the log says what would be sent; nothing is restored or sent. By hand the row may be `offloaded` or `failed` (a row marked failed by hand is the usual case: nothing fetches it meanwhile). Exit 0: switched, a dry run, or nobody plays the row. Exit 1: nobody could be switched; the `auto_switch` event and the owner's alert say why. Exit 2: settings or usage. The Plex token is only in the `X-Plex-Token` header; no URL or token is logged.

**Automatic trigger (`TIERING_AUTO_SWITCH`, default on).** `switch_live.auto_switch` is run by the runner, without anyone typing `--switch-live`, when a chunk cannot be repaired:
- a promote ends `failed` with a chunk mismatch on every copy (the promote runs ahead of the viewer, so this is before the viewer reaches the bad spot), or tierfs reports a `bad_chunk` for a row with no twin (with a twin the promote tries it first and decides);
- it checks `/status/sessions` for a session on the row. None: nothing happens and nothing is recorded;
- it then reuses `switch_live` as it is (restore, metadata wait, offset mapping, `playMedia`); a mapping that fails never falls back to the old offset;
- one switch per row at a time (in-process guard, plus the id lock the restore takes). A row with a running promote (other than the one that just ended) or a running demote is skipped, the same rule that keeps `--mark-failed` rows out of promotes;
- every attempt that found a session writes an `auto_switch` event with `outcome` (`switched`, `no_player_control`, `no_restore_path`, `mapping_failed`, `dry_run`) and a `detail`, so a read-only job can count them. `no_restore_path` also covers a restore that failed;
- any outcome but `switched` leaves today's behaviour: the row fails and the automatic re-download takes it, plus the one-time alert `auto_switch_<outcome>` with the reason. `switched` raises the alert `auto_switch`, and the row is not marked lost;
- `TIERING_APPLY` unset or 0: the read-only steps run, the log says what would happen, outcome `dry_run`, nothing is restored or sent. `TIERING_AUTO_SWITCH=0` turns the trigger off;
- `--switch-live <id>` by hand runs the same steps and writes the same event and alerts (the `auto_switch` alert carries `took_s`, the seconds the switch took). `TIERING_AUTO_SWITCH` and the once-per-process dry-run note do not apply to it.

**Live substitute (`substitute.py`; no backups saved locally).** Neither the automatic trigger nor the by-hand switch copies the replacement to local disk. The substitute is the `restore` callable `auto_switch` passes to `switch_live` (`substitute.make_restore`; `auto_switch(..., search=True)` so a row with no planned alternative is still tried). `substitute.substitute_release(db, row, deps)` is the one function that decides and builds the switch target; the e2e harness can call it with its own `Deps`.

1. **Choose** (`choose`). The planned alternative (`nzb_path2`) when it is readable, shares no message-id with `nzb_path`, and every segment is on every provider (qualify's STAT). If it is missing, dead (an NZB that cannot be read, shares ids, or has a segment missing on a provider) the indexers are searched live with qualify's own rules, `qualify.score_restore`: at or above the quality floor (a 4K row tries every 4K alternative before 1080p), a different upload (no message-id shared with `nzb_path` or the dead planned NZB), every segment STATed on every provider. Because the viewer is not asked, the pick must also be the same cut with the same sound (`qualify.Fit`, `probe.py`): a candidate whose name says another edition or other language words than ours is dropped; the candidates nearest to our resolution are tried first (the same, then higher, then lower); and the pick, the planned alternative included, is imported and its first 8 MiB are read by ffmpeg beside the head of our own stub. The run times must agree within `SUBSTITUTE_RUNTIME_TOL_S` (20 s) or `SUBSTITUTE_RUNTIME_TOL_FRAC` (0.5 %), whichever is more, and the first sound track must be in the same language. A fact that cannot be read counts as a difference. After three candidates dropped by the probe no more are tried (each costs an import). The events `substitute_pick` (title, source, run times, sound, picture heights) and `substitute_failed` count the dropped candidates by reason (`why`) and name up to 20 of them (`rejected`). If the planned check is unchecked (a provider could not be asked), the search fails or errors, or no verified candidate exists, nothing is changed: the player stays on the old file and the existing alert `auto_switch_no_restore_path` carries the reason. It never guesses. Indexer etiquette: the searches and grabs go through the shared `NewznabClient` budgets (`NEWZNAB_SEARCH_BUDGET`, default 30 per indexer per day; `NEWZNAB_GRAB_BUDGET`); a 300, 404 or 410 on an item is a strike, as in qualify; only configured indexers are asked, never new ones; and a row whose live search found nothing is not searched again for six hours (kv `substitute_search:<id>`); a search that could not be done or checked is no miss and may be tried again after ten minutes.
2. **Build** (`build`), under the old id's lock. The NZB is imported through AltMount; the head and tail are read from the remote (a zero run of 128 KiB or more in either is a missing segment (real media holds shorter zero runs, such as digital silence in LPCM audio; AltMount zero-fills a whole article of about 384-768 KB, so one side of a chunk-cut article is at least 192 KB): stop, nothing changed); a sparse stub is written (head, tail, a hole between) and a manifest with `"pending": true` and no chunk list. The new release gets a new id, because the old entry must stay served while the player is still on it. Once tierfs serves the new entry the library name is pointed at it (one atomic symlink replace; with a different extension the new name is linked first, then the old one dropped), and in one transaction the library path moves to the new row. The new row carries the new release as `nzb_path` (the planned path, or the newly archived NZB), state `offloaded`. The old row becomes `failed` with the restore note (so the orphan cleanup removes its stub after the grace days and `switch_live` finds it already restored), its `lib_path` becomes a `.dead-<id>-<name>` placeholder, and it gets events `release_dead` (its `nzb_path`, `nzb_path2`, the replacement and where it came from) and `restore_done` (the new name and size, which `switch_live` reads). Qualify finds the next night's alternative for the new row as for any row.
3. **Switch.** `switch_live` waits for Plex to show the new file, maps the offset with `watch_hold.map_offset` and sends `playMedia`, as above. This happens as soon as the offset can be placed (about a minute), long before any hash exists.
4. **Hash build** (`hash_build`; a background thread started by `build` in the runner, and left to the runner's next pass by the short-lived by-hand command). One read of the whole middle at line rate, like promote's read-ahead, recording a BLAKE3 per 4 MiB chunk and feeding the whole file's SHA-256 (the stub's head, each chunk, the stub's tail; head and tail must still be what the build wrote). Until it ends the manifest is pending, and tierfs serves the middle of a pending entry from the remote for every reader (a player does not wait for a promote): each chunk is checked for a zero run of 128 KiB or more, which AltMount leaves where a segment is missing, and a chunk with one is EIO, never bad bytes and never a `bad_chunk` event. When every chunk is hashed the row gets its `sha256` (first), then the chunk list is written and the manifest is rewritten without `pending` (with `chunks_b3`), and the row gets the event `substitute_hashed`. From then on it is a row like any other: promote checks every chunk against the chunk list and the whole file against the SHA-256, with no weaker path for a substituted row. A substitute has no earlier copy to be compared with, so the records mean "the bytes this release served when it was taken, with no missing segment"; computing them while the bytes pass through keeps promote's guarantee (it writes nothing it cannot check) without a second trust rule. A read fault or a zero run in the hash build leaves the manifest pending, leaves the row without a `sha256`, and writes `substitute_hash_failed`, which the owner is alerted about once. A row that is no longer `offloaded` (retired by a later substitute, or failed by hand) is not hashed: its file would be fetched for nothing.

tierfs, `pending` manifests: `pending` replaces the chunk list requirement (`chunks_b3` must be empty); the scan does not look for `<id>.chunks`. A promote needs the chunk list and the SHA-256, so the runner does not start one for a row whose manifest is pending: it waits (logged once per id, no failure counted) and starts once the build has written its records. A process restart during the hash build leaves the manifest pending (still served, still zero-run checked); at every pass the runner starts the build for each pending manifest whose row is `offloaded` (once per id per process, only with `TIERING_APPLY`; one build per id across processes, by an id lock).

With `TIERING_APPLY` unset the automatic switch logs its dry-run decision once per id per process, not on every repeated `bad_chunk`.

Honest limits: the player reopens the file (a few seconds of rebuffer, and its audio and subtitle choice may reset); which apps honour a proxied `playMedia` is unverified, as is the exact offset unit and `containerKey` behaviour per app; the offset mapping can fail on quiet or very different cuts, and then the player is left alone; the address the player is told must be reachable from the player (`TIERING_PLEX_PLAYER_URL`). A watched substitute is read in full twice (the hash build, then the promote). A hash build that failed is tried again only after a runner restart. A container that keeps its index at the end (some MP4s) cannot be probed and is dropped. A candidate dropped by the probe stays imported in AltMount. The automatic trigger fires only on a chunk mismatch or a `bad_chunk`; a release whose remote cannot be read at all ends as a read error and waits for the by-hand switch. The Plex side is exercised by the fakes in `tests/test_switch_live.py`, by `tests/test_substitute_real_path.py` (the real modules end to end over a local remote), and on the real server by scenarios D to H and N of `tests/e2e`.

### Rebuild encode (`stitch.py`)

A rebuilt stretch is re-encoded on the Intel GPU: decode through VA-API, encode with `hevc_qsv` (or `h264_qsv`), and no CPU video encode (`TIERING_CPU_ENCODE=0`).

The GPU is shared with Plex, so a live rebuild asks which GPU encoder opens with a short probe encode (`livestitch.pick_encoder`; a good answer is kept 60 s, "none opens" 5 s). With CPU encodes off, a look that finds none is not the end of the rebuild: the stretch waits and looks again, `GPU_OPEN_TRIES` (6) looks about two minutes in all, with the same release; only then does the error stand.

- **Preset `medium` (own-SPS stretches; shared-SPS ones run on the encoder's default, also medium).** The first choice was `veryfast`; lab 3252 scored a rebuilt 20 s stretch of a low-bitrate 8-bit HD row at SSIM 0.970 (worst second 0.900; bar 0.985 / 0.96), and the rebuild's rate cannot rise (see below), so the encoder's efficiency per byte is the lever. Lab 2709 (12-20, 1080p 10-bit HEVC) measured 32x real time and 50.6 dB at 90% of the original's rate. `medium` and `veryslow` added about 0.4 dB at 1.3x to 2.6x the time. Look-ahead (`-extbrc 1 -look_ahead_depth`) does not open on this GPU (rc 234). The encoder undershoots its target rate (about 60%), and the quality is still near-transparent, so the rate is not raised to make up for it.
- **Rate follows the room.** An interval's room is the original's bytes for that cue interval, less its other tracks. Video is encoded in chunks of about `CHUNK_S` (30 s). Inside a chunk, each run of intervals whose rooms stay within `RUN_RATIO` (0.6) of each other is encoded separately at `chunk_rate` for that run: maxrate is 0.95 x the run's smallest room, and bitrate is min(0.9 x its average room, 0.85 x maxrate). Every interval starts with its own IDR, so a run costs only an encoder start. One rate per chunk let a near-black second (2.4 kB in the original) cap 30 s of busy picture: in the 12-21 phone test, those seconds got 2-7% of the original's video bytes and looked soft.
- An interval that still comes out too big is encoded again at the rate its overshoot asks for (`MAX_RETRY`). After that it gets `floor_v`'s picture.
- **Quality is measured on the GPU too.** Labs score in a throwaway `debian:sid-slim` container (Debian's ffmpeg, `intel-media-va-driver-non-free`, `intel-opencl-icd`), capped at 1 CPU. Each picture is decoded through VA-API, mapped to OpenCL (`hwmap=derive_device=opencl`), and a `program_opencl` kernel computes luma SSIM per 8x8 block and MSE per 64x64 region. Only that table (about 3 kB a frame) comes back to the CPU. Each run first checks itself: identical pictures must score 1.0, and a 1 s offset must score clearly lower.
- **Fill pass (Quick Sync only).** The encoder lands about 60% under its target, so lab 2717 (a 16-minute stretch) left 30% of the byte budget as void and the picture looked soft. After a run's first encode, up to `FILL_PASSES` (5) asking rounds follow. Each round asks every interval whose pictures fill under `FILL_MIN` (0.95) of its room for a richer encode at `FILL_TARGET` (0.97) over its fill, at most `FILL_STEP` (2.5) times its last scale. An interval whose richer encode overflowed is next asked halfway back between its scale and the lowest that overflowed. Asks within 20% of each other share one encode at the lowest scale. An interval takes an encode's packets only if they fit its bytes and are larger than the ones it has; a fit that does not grow ends the interval. The report marks them `"fill": 1`. 4K 10-bit lab: SSIM 0.9784 mean / 0.9404 worst second before, 0.9869 / 0.9826 after, at about 2.3x the encode time (4K window 6.7 s to 15.1 s). CPU encoders and runs with an open-GOP key skip it. Live stitches run round 0 on deploy 71's constants (`LIVE0_MIN` 0.8, `LIVE0_TARGET` 0.92, `LIVE0_STEP` 1.8; it ran at 1.88x real time on a 4K row) whatever the time, and later rounds only while 30 s (`LIVE_LEAD_S`) of picture stays built ahead of the viewer: before each encode of a later round the fill stops if the last encode's wall would end past the piece's deadline, which is the time the viewer's lead (taken as playing at 1x from when they waited, over the picture built since) would fall under 30 s. Offline rebuilds always run every round.
