# Glacier mover

Nightly Unraid User Script with two phases that share one nightly cap (`PHASES`, default `evict fill`):
- **evict**: moves what keeps disk1 awake (the data of every torrent that is not paused, plus `EVICT_HOT_ROOTS`) from disk1 to disk2, so disk1 can spin down;
- **fill**: moves the least-recently-opened media from disk2/disk3 to disk1 until disk1 is ~98% full. Data of seeding or queued torrents stays where it is.

disk1 = glacier, disk2 = warm (seeding, hot data), disk3 stays empty and asleep until disk2 fills. Up-moves (Unspin) and cache-to-array down-moves (Mover Tuning) are separate plugins; this only does glacier.

Dry run unless called with `--apply`. Pure bash plus stock Unraid tools (rsync, find, awk, sort, sha256sum, fuser/lsof, curl). No python3 on the host.

## What it will move (allowlist)
Only files that are all of:
- under a `MEDIA_ROOTS` folder (default `data/Media`, relative to `/mnt/diskN`; the Plex share is not a default root);
- video/audio/audiobook (`MAIN_EXT`) or a subtitle/`.nfo` sidecar (`SIDE_EXT`). A sidecar moves only together with a main file whose name it starts with, same folder, as one unit. Orphan sidecars (`tvshow.nfo`) stay;
- not modified in the last `MIN_AGE_DAYS` (30);
- not open right now (`fuser`, else `lsof`), checked at planning, again right before the copy, and again right before deleting the source.

Never moved even if the extension matches: any path part named Downloads, Incomplete, InfluxDB, Docker, Documents, Sandbox, ollama-models, appdata, system, domains, Vault, bloom-ledger, GC (case-insensitive; `EXCLUDE_NAMES`), or containing `timemachine` or `resell` (`EXCLUDE_CONTAINS`); `*.sparsebundle`; database files (`.db .sqlite* .tsm .wal .shm`); VM disks (`.img .qcow2 .vdisk ...`); anything in or under a hidden (dot) name.

Hardlinked files move as a group (all links on that disk, copied with `rsync -H`) or not at all. A group with any link outside the media roots (Downloads, another share), any link that fails a rule above, or a link count that doesn't match, is skipped whole.

## Evict (disk1 -> disk2)
- Torrent data: `GET $TIERING_API/tiering/active-roots` lists the content root of every torrent that is not paused, stopped or erroring. Roots inside the `EVICT_SHARE` share (`data`) with data on disk1 are evicted whole, any file type, no age limit. A root that would sweep a whole folder (`data/Downloads`, `data/Media/TV`) is ignored with a warning. No answer: torrent data stays this run, hot roots still move.
- Hot roots: every file under `EVICT_HOT_ROOTS` (`data/Documents data/ollama-models`) except database and VM disk files.
- Hardlinks: one scan of disk1 finds every link of each inode, so a pack hardlinked into the library moves with its library link and stays linked; torrents sharing an inode (cross-seeds) become one unit and one pause. A unit with a link in a never-touch folder (`EVICT_NEVER_TOP`: Sandbox, Vault, bloom-ledger, appdata, ...; or containing `timemachine`/`resell`), a sparsebundle, or a link count that doesn't add up stays on disk1 and is listed in the summary.
- The gate runs without `keep_seeding`, so complete torrents are paused around the move and resumed after; downloading/checking/erroring ones wait. Deluge holds seeding files open, so the open-file check happens after the pause (it still skips a file that stays open).
- Folders a move empties on disk1 are removed when the same folder exists on disk2 (never `data` or `data/Downloads`).
- disk2 never goes past `EVICT_DEST_PCT` (95%).
- Spindown: looking for torrent and hot data on disk1 would wake it, so evict skips the look when Unraid reports disk1 spun down (`/var/local/emhttp/disks.ini`) and its read counter (`/proc/diskstats`) has not moved since the last live run ended: nothing on it was read, so nothing on it is hot. The counter is noted in `/var/run/glacier-reads` (RAM, resets at reboot like the counter) after a live run whose evict finished. No note, a reboot, or an unreadable file means evict looks as before. `EVICT_IDLE_SKIP=0` looks every night.
- A live evict needs disk1 excluded from the share (`shareExclude="disk1"` in `/boot/config/shares/data.cfg`, or an include list without disk1); otherwise new downloads land on disk1 again and the run skips evict. A dry run warns and plans anyway.
- In a dry run, fill counts the room evict would free on disk1.

## Each move
Copy (`rsync -aHAXS`: times, perms, owner, ACLs, xattrs) -> verify (size, mtime, sha256 of source vs copy) -> confirm the source did not change and is still closed -> delete the source. A failed verify deletes only the copy and leaves the source. Existing destinations are never overwritten. Paths are `/mnt/diskN/...` only, never `/mnt/user`.

Fill stops when disk1 reaches `TARGET_PCT` (98), evict when disk2 reaches `EVICT_DEST_PCT` (95); both stop at `NIGHTLY_CAP_BYTES` (1.5 TB) together, evict first.

Fill only starts on a source disk that is over `FILL_START_PCT` (85) used, and moves from it until it is down to `FILL_STOP_PCT` (75), so most nights fill moves nothing and a full disk gets one bigger move (spread over nights by the cap). `FILL_START_PCT=0` fills whenever disk1 has room (the old behavior). In a dry run, the source disk counts the bytes evict would put on it.

## Plex yield and run status
Both files live in `STATE_DIR` (default `/mnt/cache/appdata/ollama-queue/state/glacier`, which the ollama-queue container sees as `/home/queue/state/glacier`). The run creates only the last folder, and only when its parent exists; otherwise neither file is used. Dry runs use neither.
- `plex-busy`: the queue's Plex watcher touches it while Plex is streaming. Before each unit, a live run that finds it less than `PLEX_BUSY_MAX_AGE` (600) seconds old logs `YIELD`, checks again every `YIELD_POLL_SEC` (60), and stops for the night if the move window closes while it waits. An older file is ignored, so a dead watcher never blocks moves. The notification says how long it waited.
- `glacier-status`: one line `<epoch> <state> phase=evict|fill moved_bytes=N yielded_sec=N [reason=...]`, written atomically at start, before each unit, while waiting, and on exit. States: `start`, `moving`, `yield`, `done`, `stopped` (`reason=window` or `reason=signal`), `failed` (`reason=copy`, or no reason when the run died early).

## Ranking and access times
Ranked by atime (`stat` only, file contents are never read for ranking). Today the disks are mounted `noatime`, so atime is roughly the date each file was added; the script warns and still works. After access times are turned on (`relatime,nodiratime`), ranking becomes real last-opened. `REQUIRE_ATIME=1` makes it abort on `noatime` instead.

## Torrents
Torrents are paused around each move and never removed. The path the torrent sees (`/mnt/user/...`) does not change when a file goes disk to disk, and `rsync -a` keeps size and mtime, so a resumed torrent keeps seeding with no recheck.

1. Classification, once per chunk: `POST $TIERING_API/tiering/torrent-gate` (no side effects). `free` = no torrent owns the file. `pause` = every owning torrent is complete (progress 100) in a known healthy state. `wait` = an owner is incomplete, erroring, checking or unknown: the unit is skipped and retried another night. The fill phase adds `keep_seeding=1`: an owner that is seeding or queued also means `wait` (only already-paused torrents' data goes to disk1), and `torrent-pause` refuses such owners. API unreachable or no answer: also `wait` (fail safe). There is no seed-time rule; the weekly stalled-seed cleanup stays the only thing that unseeds.
2. Per unit, right around the move (not per chunk): `POST /tiering/torrent-pause` with the unit's paths pauses the owners and returns the hashes it paused. The mover waits `PAUSE_SETTLE_SEC` (3) for Deluge to close the files, re-runs the open-file check inside `move_unit`, moves, then `POST /tiering/torrent-resume` with those hashes. Resume happens on every outcome (moved, skipped, failed). If the pause call fails, the unit is treated as `wait`.
3. A torrent already paused by someone else is not paused and not resumed (the file still moves). The resume endpoint only resumes hashes the gate paused.
4. Crash safety: the server keeps a ledger of paused hashes + time (`TIERING_PAUSE_STATE_PATH`, default `/data/tiering_paused.json`). Every gate/pause/resume call first resumes entries older than `TIERING_PAUSE_MAX_MIN` (default 360). The mover also resumes its own paused hashes from an EXIT/INT/TERM trap. If a user pauses a torrent by hand after the gate paused it, the stale auto-resume can resume it.
5. Dry run never calls pause/resume; it prints `WOULD MOVE ... [torrent: pause]`.

Rebuild/redeploy the plex-automation container so the new endpoints exist (`tiering_gate.py` is in the Dockerfile). `TIERING_API` has no default: set it to the container's URL (the User Script wrapper exports it). On Unraid the host often cannot reach a br0 container IP, so use an address the host can reach. Keep `/data` persistent so the ledger survives a container restart.

## Install (User Scripts plugin)
1. Copy `glacier-mover.sh` to `/boot/config/plugins/user.scripts/scripts/glacier-mover/script`:
   ```
   mkdir -p /boot/config/plugins/user.scripts/scripts/glacier-mover
   cp glacier-mover.sh /boot/config/plugins/user.scripts/scripts/glacier-mover/script
   ```
   Or make `script` a two-line wrapper that sets env vars and runs `bash /boot/config/glacier-mover.sh "$@"`.
2. Settings -> User Scripts: set the script to run **Custom** with cron `0 22 * * *` (22:00 local). Live copies stop at the end of `MOVE_WINDOW` (default `22:00-06:00`, host local time, may wrap midnight; `""` = any time); a unit that would start after it waits for the next night.
3. Dry run first: click "Run Script" with no flag, read the output. Check the allowlist roots, rejected-by-rule counts, per-disk counts and the top-20 folders.
4. When happy, change the script body to run `--apply` (or the wrapper: `exec bash .../glacier-mover.sh --apply`).
5. Set `LOG_DIR=/mnt/cache/appdata/tiering` to keep the log across reboots (default is `/var/log/tiering`, which is RAM). One Unraid notification per run with moved/failed/skipped counts.

Settings via env vars (defaults in the script header): `PHASES MEDIA_ROOTS GLACIER SRC_DISKS TARGET_PCT FILL_START_PCT FILL_STOP_PCT NIGHTLY_CAP_BYTES MIN_AGE_DAYS EXCLUDE_NAMES EXCLUDE_CONTAINS MAIN_EXT SIDE_EXT EVICT_TO EVICT_SHARE EVICT_HOT_ROOTS EVICT_DEST_PCT EVICT_NEVER_TOP SHARE_CFG TIERING_API PAUSE_SETTLE_SEC NOTIFY_ON_DRY LOG_DIR TURBO_WRITE TURBO_MIN_BYTES EVICT_IDLE_SKIP MOVE_WINDOW STATE_DIR PLEX_BUSY_MAX_AGE YIELD_POLL_SEC`. `PHASES=fill` turns evict off.

## Turbo write
A live run turns Unraid's turbo write on (`mdcmd set md_write_method 1`, reconstruct write) just before its first copy and sets it back to read/modify/write (`0`) when it ends, including on INT/TERM. Copies to the array run much faster, but every array disk spins while the run copies. If the setting already reads `1` in `/var/local/emhttp/var.ini` (turned on by hand), the run leaves it alone both ways. The value to restore is kept in `/var/run/glacier-turbo-write.restore` until it is set back, so a run that was killed outright is undone by the next run (dry runs too). Dry runs and runs with nothing to move never touch it. `TURBO_WRITE=0` turns this off. Turbo is only used for a phase that plans at least `TURBO_MIN_BYTES` (100 GB): a smaller move uses read/modify/write, so only the disks in the copy and parity spin up (`0` = any size). Settings -> Disk Settings keeps showing the saved choice (Auto); a reboot applies the saved choice again.

The run aborts if the array is stopped, a parity check/rebuild is running, or another glacier run holds the lock. If the mover is running (its pid file `/var/run/mover.pid`, which Mover Tuning also writes, or a process named `mover`), a live run waits for it to finish, at the start and before each unit, so both share one spin-up; if the move window ends first, the rest waits for the next night. A dry run goes ahead with a warning.

## Deploy with compose (offload tier)

`docker-compose.tiering.yml` adds one service to the stack: `tiering`, a single container (image built from `tiering/Dockerfile`) that runs tierfs (the FUSE mount) and the offload runner. `offload/supervise.py` is its main process: it starts tierfs, waits for its health check, then starts the runner. If the runner exits it is started again after a back-off (10 s, doubling to 5 min) while the mount stays up; if tierfs exits, the runner is stopped and the container exits, so Docker restarts both. `docker stop` stops the runner first, then tierfs, which unmounts. The service is not loaded until `.env` says so, and the runner is a dry run until `TIERING_APPLY=1`.

1. Host, once per array start (User Scripts, "At Startup of Array"): `bash tiering/tierfs-host-mount.sh`. It makes `TIERFS_MOUNT` a shared mount point and creates its `fs/` subfolder, where tierfs mounts, so the FUSE mount reaches the host.
2. Make the state folders: `mkdir -p "$TIERING_STATE_DIR"/{manifests,events,nzb}` and one stub folder per media disk (`mkdir /mnt/diskN/.stubs`).
3. Fill the "Offload tier" block in `.env` (see `.env.example`; `TIERING_IP` is one free address on br0) and uncomment `COMPOSE_FILE=...`.
4. Plex and each arr: add a path mapping `TIERFS_MOUNT` -> the same path in the container, access mode **Read Only - Slave**. Map `TIERFS_MOUNT` itself, not `fs/`. Library symlinks point at `TIERFS_MOUNT/fs/<id><ext>`, so the path must be identical everywhere. A container gets the mount, and every remount after a tierfs restart, whether it started before or after tiering (slave propagation); one mapped without Slave sees an empty folder and every offloaded file looks broken.
   - Why `fs/`: when tierfs mounted at `TIERFS_MOUNT` itself, a container created while the mount was up (an update or a rebuild) held that one FUSE mount, and after a tierfs restart it kept the dead copy: "Transport endpoint is not connected" until the container was restarted. With the mount one level down, the mapped path is always the shared directory.
   - Moving from that layout: `./update.sh` recreates tiering with the mount at `fs/`, and the runner points the existing library symlinks there at its first start (APPLY only; event `relinked`). Then restart Plex and the arrs once, so they drop the old mount.
5. `./update.sh`, then check `docker logs tiering` (supervisor lines start with `supervise:`). The dry run logs `plan: demote ...` lines; read a night of them before setting `TIERING_APPLY=1`.

### AltMount (usenet store)

The same file also defines `altmount` (`ghcr.io/kipsilabs/altmount`, pinned to a release; no docker.sock, `/mnt` mount, FUSE or SYS_ADMIN). It joins the tiering container's network (`network_mode: service:tiering`), so the runner reaches it at `http://localhost:8480` (loopback, so no `TIERING_ALTMOUNT_ALLOW_HTTP`) and you open the UI at `http://TIERING_IP:8480`. Its config lives in `ALTMOUNT_CONFIG_DIR` (default `/mnt/user/appdata/altmount`).

1. `.env`: set `ALTMOUNT_JWT_SECRET` (`openssl rand -hex 32`). AltMount refuses to start without it while login is required (its default); the tiering service is not affected, altmount just restarts until the secret is set. Set `TIERFS_REMOTE_BASE=http://localhost:8480/webdav`, `ALTMOUNT_URL=http://localhost:8480`, and leave `ALTMOUNT_MOUNT_PATH` empty.
2. `./update.sh`, open `http://TIERING_IP:8480`, create the admin user.
3. Once a usenet provider is bought: Configuration > Providers > Add Provider (host, port, credentials, max connections, SSL). Then Configuration > WebDAV: change the default `usenet`/`usenet` credentials, and Configuration > SABnzbd: enable it and add the category you use for `ALTMOUNT_CATEGORY`.
4. Copy the WebDAV user/password and the API key from the UI into `TIERFS_REMOTE_USER`, `TIERFS_REMOTE_PASS` and `ALTMOUNT_API_KEY` in `.env`, then `./update.sh` again.

Recreating `tiering` leaves altmount on a dead network namespace; `docker-compose up -d` (update.sh) recreates both, but after a manual recreate run `docker-compose up -d --force-recreate altmount`.

To pause offloading without touching the mount, create the pause file: `touch "$TIERING_STATE_DIR/runner.paused"`. The runner stops within a second and is not started again; tierfs keeps serving offloaded files, and the health check counts a paused runner as healthy. Delete the file to resume. Do not stop the container to pause: offloaded files do not open while tierfs is down, and a container restart drops any stream reading an offloaded file at that moment. Promote every file back before removing the tier.

Alerts (`alerts.jsonl` in the state folder) are only written to that file and the runner log. Nothing pushes them yet.

## Offload intake (Python, `tiering/offload`)
Env for the intake clients (the design is in `OFFLOAD_DESIGN.md`):
- `TIERING_ARR_PATH_MAP` (`arr_prefix=share_prefix`, optional) maps Radarr/Sonarr paths to share paths; `TIERING_PATH_MAP` (`share_prefix=disk_prefix`, one entry per disk) finds the file to stat. `register` stores the share path.
- `NEWZNAB_SEARCH_BUDGET` (30 per indexer per 24 hours), `NEWZNAB_GRAB_BUDGET` (10 per 24 hours), `NEWZNAB_MIN_INTERVAL_S` (2) and `NEWZNAB_GRAB_INTERVAL` (1) keep the indexers from banning the account. An indexer is dropped for the window after 3 errors in a row, or on a 429. The client can keep these budgets in a file (`state_path`), so a restart does not reset them.

## Offload runner (deploy)

`python -m offload.runner` is the long-running process that applies the hot set (see `OFFLOAD_DESIGN.md`). It is a dry run unless `TIERING_APPLY=1`. With `TIERING_APPLY=1` it refuses to start without `TIERING_GATE_PATH_MAP`, `TIERFS_STUB_ROOTS`, `TIERFS_EVENTS` (its directory must exist), `TIERFS_MOUNT` and `TIERFS_MANIFESTS`, and unless every disk prefix in `TIERING_PATH_MAP` is covered by a `TIERING_GATE_PATH_MAP` entry. A disk path no gate entry covers is never sent to the gate and counts as not free.

`lib_path` in the database is the share path, the one Plex reports. The runner and ops resolve the disk path at the moment they need it, and a file that is not on exactly one disk is skipped and logged.

Container requirements:
- `pid: host`. Plex reads through Unraid's user share, so only the shfs daemon's open file descriptor shows that a file is in use. The runner has to see host processes to find it.
- `cap_add: SYS_PTRACE`, so it can read `/proc/<pid>/fd` of those processes.
- `TIERING_PROC_CANARY`: a comma list of `comm` names, every one of which must be visible from the runner: the media server (`Plex Media Serv`, the kernel cuts `comm` to 15 characters, so write it cut) and the user-share daemon (`shfs`). If it is unset or any name is not visible, the open-file check says "not clear" and ops refuses to demote, so a container that does not see host processes cannot demote.
- Two kinds of mount: the share at the path Plex uses (so `lib_path` reads) and each `/mnt/diskN` (where file operations run, never through the share's FUSE layer).

The shape of these requirements (`docker-compose.tiering.yml` is the real service, which adds tierfs's needs: `/dev/fuse`, `SYS_ADMIN`, `apparmor:unconfined` and the mount itself):

```yaml
services:
  tiering:
    image: plex-automation
    command: python -m offload.supervise
    pid: host
    cap_add: [SYS_PTRACE]
    volumes:
      - /mnt/user/media:/media                 # the share, at Plex's path
      - /mnt/disk1:/mnt/disk1
      - /mnt/disk2:/mnt/disk2
      - /mnt/cache/appdata/tiering:/state
    environment:
      TIERING_DB: /state/tiering.db
      TIERING_APPLY: "0"                       # "1" to apply
      TIERING_PROC_CANARY: "Plex Media Serv,shfs"
      TZ: Area/City                            # the demote window is local time: set your zone
      TIERING_PATH_MAP: /media=/mnt/disk1/media,/media=/mnt/disk2/media
      TIERING_ARR_PATH_MAP: /tv=/media/tv,/movies=/media/movies
      TIERING_GATE_PATH_MAP: /mnt/disk1/media=/data/media,/mnt/disk2/media=/data/media
      TIERFS_STUB_ROOTS: /mnt/disk1/.stubs,/mnt/disk2/.stubs
      TIERFS_MOUNT: /tierfs
      TIERFS_MANIFESTS: /state/manifests
      TIERFS_EVENTS: /state/events.jsonl
```

Path settings, each a comma list:
- `TIERING_PATH_MAP`: `share_prefix=disk_prefix`, one entry per disk; several entries may share one share prefix (`/media=/mnt/disk1/media,/media=/mnt/disk2/media`). Only a candidate that exists counts.
- `TIERING_ARR_PATH_MAP`: `arr_prefix=share_prefix`, for arrs that see other paths than Plex (`/tv=/media/tv`). Used by register.
- `TIERING_GATE_PATH_MAP`: `disk_prefix=deluge_prefix`, the disk path in the torrent client's namespace. Several disk prefixes may map to one client prefix.
- `TIERING_ONLY_PATHS` (required in the compose file): an allowlist for demotes, for a first live test on one file. Comma- or newline-separated library paths as the runner stores them (the share path, after `TIERING_PATH_MAP`), or `@/path/to/list.txt` with one path per line (`#` comments and blank lines ignored). Only those files are ever offloaded; every other file is skipped before `qualify`, so no remote or indexer call is made for it. Promotes, reconcile, the weekly check and the idle clocks work for every row. Exact match only (no globs); `all` lifts the restriction; unset or blank is an error: the runner logs it every pass and demotes nothing (promotes and the rest still run), and compose refuses to start; a value or `@` file holding only commas or `#` lines stops the start instead of meaning "all files". An `@` file is read again at the start of every pass, so edits apply without a restart; if it cannot be read, or holds no paths, that pass demotes nothing (it never means "all files"). The runner logs the path count at start (not the paths) and warns with a count when listed paths match no row; a dry run logs the skipped demotes at debug level and their count at info.
- `TIERING_SINGLE_PROVIDER` (optional, default `0`): `1` lets the runner start with only `NNTP_PRIMARY_*` set. Qualify, the restore-path check and the weekly check then STAT on the primary alone, so a file whose articles one provider lost is caught only if that provider is the primary. Meant for a first live test or until a second provider is set up; with a secondary configured it changes nothing. Without it, a missing secondary stops an APPLY start.
- `ESCALATION_QUEUE_URL`, `ESCALATION_QUEUE_TOKEN`, `ESCALATION_REPO` (optional, all three or nothing): indexer answers that cannot be read at all are counted by shape and reported to the queue's `POST /api/escalations` (`offload/escalate.py`), which may file one fix issue on this repository. Only the answer's structure leaves the container, never its values. `ESCALATION_REPO` is this repository as `owner/name`. Any unset: nothing is sent.
- `TIERFS_STUB_ROOTS`: one stub directory per disk (`/mnt/disk1/.stubs,/mnt/disk2/.stubs`). Ops picks the one on the same disk as the file.

`TIERING_DEMOTE_WINDOW` is local time in the container, so set `TZ` (without it the window runs in UTC).

`TIERING_MAX_BG_READS` (default 25, 0 = no background whole-file reads): one counter in the state DB of whole-file remote reads in the last 20 hours. Background reads (qualify's full read, the monthly sample and its second read, a substitute's hash build) take from it before they start and are skipped while it is spent; qualify says `hash_unsure`, the sample leaves the row for the next rotation, the hash build is asked again later. A promote or a restore is counted but never refused, so a viewer is never turned away (a busy day can therefore leave less for the night). A qualify's whole-file read also counts against `TIERING_DEMOTE_GB_PER_NIGHT`, whatever its verdict, and a qualify the indexers could not answer pauses the night's other demotes (45 minutes, or for the rest of the night after the last try). The runner logs the count when the nightly check ends and reports it as `whole_reads_20h` in the pass counts.

`TIERING_ORPHAN_GRACE_DAYS` (default 7, 0 = off): when Sonarr or Radarr upgrades or deletes an offloaded file, the row becomes `failed` with `restore_note` "L replaced" and its stub and manifest stay. After this many days the runner removes that stub (`<stub root>/<id><ext>` only) and the manifest, marks the row "orphan cleaned" and clears its `lib_path` (so register can take the new file at that path), logs `orphan_stub_removed` and raises one `orphan_stubs_removed` alert per pass (count, bytes freed). It keeps everything, logging why once per id, unless the stub has one link, `L` is not a tierfs symlink on any disk, the manifest names the same stub, and nothing has the stub open. A dry run only logs. It never touches `L` or the library.

`TIERING_AUTO_REDOWNLOAD` (default 1, `0`/`false`/`no`/`off` turns it off; acts only with `TIERING_APPLY=1`) and `TIERING_LOST_CONFIRM_DELAY_S` (default 3600): a row whose exact copy fails (a promote that ends in a chunk mismatch, or a nightly check that finds an article gone) is only marked lost. The flow then (1) asks again from scratch: if AltMount answers 404 for the import, the stored NZB is imported again and the row follows; every article of the exact NZB is asked for (STAT) on every provider; with all there, the failed chunk is read again. A copy that reads right goes back to `offloaded` (L put back if it was missing); an answer that cannot be had ("unsure") waits. (2) Only when the loss is seen again at least `TIERING_LOST_CONFIRM_DELAY_S` later does it act. (3) A row with a restore path is restored (needs `TIERING_AUTO_RESTORE=1`), the arr file and L are left alone, and such a row does not count toward `mass_loss`. (4) Otherwise the arr must offer at least one release it does not reject (`rejected` false) and that is not the dead one (guid, or title against the row's release name), and the arr item must match the row's imdb or tvdb id; if not, nothing is deleted and `lost_no_way_back` (or `redownload_failed`) is raised once. (5) The delete takes the row's id lock (the one promote and restore hold), is skipped while anyone is watching or a promote runs, and writes its intent to the state DB first; after a crash the next pass asks the arr whether the file record is gone (then it searches) or not (then it rolls back and puts L back). A lost row whose L is missing is handled the same way (a restore, or a search for a replacement). Alerts: `lost_file`, `lost_recovered`, `lost_no_way_back`, `lost_l_missing`, `redownload_requested`, `redownload_done`, `redownload_stalled`, `mass_loss`, `orphan_l_incomplete`. `--reset-redownload` forgets the pending list.

`TIERING_AUTO_RESTORE` (default 0): `1` makes the runner restore a file from its restore path (`nzb_path2`, a different release) after a `bad_chunk` or a `promote_short_remote`, and for a confirmed lost row, once per id and process (the lost flow retries a failed restore up to 3 times), in its own thread; the outcome is a `restore_done` or `restore_failed` alert. Off, the row just stays `failed` as before. A dry run only logs. The same restore, for one row on demand: `python -m offload.runner --restore <id> [--release-name]` (a dry run unless `TIERING_APPLY=1`; it does not take the runner lock, so it can run beside the runner). By default the restored file keeps L's base name with the restore file's extension; `--release-name` uses the restore release's own file name. The restore imports `nzb_path2` through AltMount, copies the media file next to L, verifies it (size, no zero-filled hole, SHA-256 against a second full read), swaps it in and drops the symlink. The row ends `failed` with `restore_note` "restored from the restore path"; the old stub and manifest stay until the orphan cleanup above removes them after `TIERING_ORPHAN_GRACE_DAYS` (that cleanup also frees the row's `lib_path`, so register can add the new file). Afterwards Radarr (`RescanMovie`) or Sonarr (`RescanSeries`) is asked to rescan, and Plex gets a partial scan of the folder when `PLEX_URL` and `PLEX_TOKEN` are set (otherwise that is skipped and noted in the `restore_notify` event). Keys and tokens are only sent in headers. See OFFLOAD_DESIGN.md, "Restore path".

`--switch-live` (move a player that is watching an offloaded file onto another release of it; the automatic switch below, started by hand, on the same code path): `python -m offload.runner --switch-live <id> --check` lists the Plex sessions playing that row and whether each player accepts remote control (read-only, always safe). `python -m offload.runner --switch-live <id>` is a dry run unless `TIERING_APPLY=1`: a dry run does every read step and logs what it would send. A live run (1) finds the sessions on the row, (2) leaves any player that does not accept remote control on the old file (and restores nothing if none does), (3) puts a substitute in the row's place unless one already is: the planned alternative, else a live indexer search, picked only when it is the same cut with the same sound (run time and first sound track probed from the first bytes of both files); it is served from Usenet through tierfs, with no local copy, under a new row id at the same library path, (4) waits up to two minutes for Plex's partial scan to show a part of the new file's size, (5) reads each player's position again, maps it onto the new release by the sound around it (`watch_hold.map_offset`), and sends `playMedia` at that position through the Plex server's player proxy. If the mapping is not confident, the scan does not show up in time, or the command fails, that player is not switched and keeps reading the old file; the run says so and exits 1. Like the automatic switch it writes an `auto_switch` event and tells the owner through `TIERING_ALERTS` (`auto_switch` with `took_s` when it switched, else `auto_switch_<outcome>` with the reason; the `substitute_pick` or `substitute_failed` event counts the dropped candidates by reason). The new row gets its SHA-256 and chunk list from the runner's hash build (one read of the whole file) and is then promoted and demoted like any row. `SUBSTITUTE_RUNTIME_TOL_S` (20) and `SUBSTITUTE_RUNTIME_TOL_FRAC` (0.005) set how far two run times may differ and still count as the same cut. Needs `PLEX_URL`, `PLEX_TOKEN`, `TIERFS_MOUNT`, and ffmpeg and numpy in the image (the tiering image has them). `TIERING_PLEX_PLAYER_URL` (optional) is the Plex address the player is told to fetch from, when it differs from `PLEX_URL`. The player reopens the file, so expect a few seconds of rebuffer. Limits: which apps accept a proxied `playMedia` is not verified; a player that is not listed by the server with the `playback` capability is only tried when it answers a proxied timeline poll. A live switch makes no full local copy: it picks the planned alternative or, when that is missing or dead, searches the indexers for one (same quality floor, a different upload, every segment on every provider), imports it through AltMount, serves it from a remote-backed stub and moves the player as soon as the offset maps; the chunk hashes are built in the background and, until then, tierfs refuses any chunk with a zero run. If nothing usable is found or a check could not be made, the player is left alone and the alert says why. See OFFLOAD_DESIGN.md, "Live release switch".

`--mark-failed <id> [--undo]`: a live Plex session on an offloaded file starts its promote at once, and a restore cannot run beside a promote. To switch a playing file whose release can no longer be fetched (or as a test), mark the row first: `python -m offload.runner --mark-failed <id>` sets an `offloaded` row to `failed` (`restore_note` "marked failed by hand"), the state a bad chunk leaves. No promote runs for it, tierfs keeps serving its stub, and `--restore` or `--switch-live` can run while it plays. `--undo` puts a row marked this way back to `offloaded`; it never touches a row that failed for a real reason. A dry run unless `TIERING_APPLY=1`. It reads only `TIERING_DB` and `TIERING_APPLY`.
`TIERING_AUTO_SWITCH` (default 1; `0`, `false`, `no` or `off` turns it off): when a chunk cannot be repaired by provider failover or the twin (a promote ends with a chunk mismatch on every copy, or tierfs reports a bad chunk on a row with no twin) and a Plex session is playing that row, the runner runs the `--switch-live` flow for it by itself: put the substitute in place, wait for Plex's metadata, map the offset, `playMedia`. It needs `PLEX_URL` and `PLEX_TOKEN`. Only with `TIERING_APPLY=1`; otherwise it logs what it would do. With no restore-path release, no player that accepts remote control, or a failed offset mapping nobody is moved: the row fails as before and the re-download flow takes it, and the alert `auto_switch_no_restore_path`, `auto_switch_no_player_control` or `auto_switch_mapping_failed` says why. Every attempt writes an `auto_switch` event with the outcome (`switched`, `no_player_control`, `no_restore_path`, `mapping_failed`, `unconfirmed`, `dry_run`); a player counts as switched only once its Plex session shows the new file, and one that was sent `playMedia` but never shows it raises the alert `auto_switch_unconfirmed`; one switch per row runs at a time. See OFFLOAD_DESIGN.md, "Live release switch".


### Restub (after data loss)

If a stub (and its library symlink) is lost but the state DB and `TIERFS_MANIFESTS` survive, rebuild them from the remote's head and tail only (no full download):

```
python -m offload.runner restub              # dry run: lists missing/damaged stubs and missing links
python -m offload.runner restub --apply      # rebuild (needs TIERING_APPLY=1)
python -m offload.runner restub --cap 25     # at most 25 files this run (default TIERING_RESTUB_CAP=10)
```

It needs `TIERING_DB`, `TIERFS_MANIFESTS`, `TIERFS_MOUNT`, `TIERFS_STUB_ROOTS`, `TIERING_PATH_MAP` and the AltMount reader settings (`TIERFS_REMOTE_BASE`, `_USER`, `_PASS`). It refuses when AltMount is down or a stub root is not mounted, reports rows whose manifest or chunk list is gone (they cannot be rebuilt), never replaces a regular file at `L`, and marks a row `failed` with an alert in `TIERING_ALERTS` (`restub_unreadable`) when its head or tail articles are gone. Safe to rerun. Details: "Restub" in `OFFLOAD_DESIGN.md`.

Alerts go to `TIERING_ALERTS` (JSON lines): `bad_chunk`, `slot_timeout`, `promote_failed`, `promote_retrying` (3 failures in a row; retries back off from 5 minutes, doubling to 6 hours), `promote_worker_died`, `demote_failed`, `register_failed`, `weekly_failed`, `history_shrunk`, `orphan_stubs_removed` (once per pass that removed any), `restub_unreadable` (from the restub command), `altmount_unreachable` (once a night, when AltMount still refuses imports on a row's last try), and once per id `promote_short_remote`, `takeover_orphan`, `promote_disk_full` (a promote waits because the disk beside the stub is too full or a stub write hit ENOSPC; the row stays `promoting` and it is not counted as a read error), `promote_write_error` (another local write error, same handling), `promote_stub_unrepairable` (the stub head or tail was damaged and the remote cannot give it back), `substitute_hash_failed` (a substitute's hash build hit a read fault or a missing segment; the row cannot be promoted until it is built), `l_missing` and `promote_stuck`. A row flagged by the weekly check is promoted whether or not the hot set wants it. The runner follows `TIERFS_EVENTS` all the time: the first `want` for a file starts its promote within 1 second, outside `TIERING_PROMOTE_CONCURRENCY`, and later `want`s move the promote's cursor. A live Plex session on an offloaded file counts as a `want`. While someone watches a file, its promote fetches `TIERING_PROMOTE_STREAM_FETCHES` (default 6) chunks at once, and every other promote and the demotes pause until it is done. A file whose qualify found a twin (a second upload of the same bytes) is promoted from either copy: a chunk the first copy fails for `TIERING_PROMOTE_SWITCH_S` (default 20) is read from the other, and while someone watches, a chunk still out after `TIERING_PROMOTE_HEDGE_S` (default 10) is asked of both. An offloaded file keeps 20 minutes of play on local disk (`TIERING_HEAD_MIN_S`, default 1200) and at least 20% of the file. The play time is Plex's, else the one Radarr or Sonarr measured from the file; a file with neither, one under 30 minutes of play (`TIERING_MIN_PLAY_S`, default 1800), or one too short for that head to leave 20% offloaded stays whole. A `want` ignores the retry backoff but not more often than every 60 seconds per file, and never retries a `failed` row. The weekly check runs on start-up and at the start of the demote window when the last run is 7 days old (`kv weekly_last_ts`); that night's demotes wait for it, and a failed run alerts and is retried after an hour. Flags come only from `weekly_flag` events (cursor `kv weekly_flag_cursor`) and end when the promote finishes. A qualify result of `nzb_unsure` (indexers) or `import_unsure` (AltMount did not answer) means try later: nothing is written, and the file is tried again 45 minutes later the same night (up to 3 qualifies a night, not for `grab_failed`), then the next night. One Newznab client serves qualify and the weekly check; its budgets live in `TIERING_NEWZNAB_STATE` (default `newznab_state.json` next to `TIERING_DB`), the weekly report in `TIERING_WEEKLY_REPORT` (default `weekly_report.md` there). `/healthz` reports `worker_deaths` and `stuck_promotes`. The runner keeps its own last-play time per title in the state DB; when Plex's play history is empty or over 20% shorter than last time it refuses that night's demotes (after a deliberate purge, `DELETE FROM kv WHERE key='history_count'`). A register with errors, or with missing or ambiguous files over 5% of the files it listed, blocks that night's demotes.

## Tests (run on a Linux test box)
```
bash tiering/tests/test_glacier.sh        # fake /mnt tree, df and torrent gate stubbed
python -m pytest test_tiering_gate.py     # the endpoint, Deluge mocked
```
