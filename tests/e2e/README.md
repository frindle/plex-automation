# Plex offload end-to-end tests

A real, headless Plex player (plex-mpv-shim with mpv `vo=null ao=null`) runs in claude-sandbox.
It registers with the server over GDM, shows up in `/clients` with `playback`, and the server
proxies play and control commands to it exactly as it does for a phone. It uses only the
server's own token (inside the tiering container); it never touches plex.tv.

- `player/player.sh install|start [server-ip]|stop|status|block|unblock` runs the player. `block` closes its control port
  (scenario I); `unblock` reopens it. `hello.py` is a unicast GDM fallback if multicast does not reach the server.
- `plex_e2e.py` runs inside the tiering container: `docker exec -i tiering python3 -I - <scenario>... < plex_e2e.py`.
  It prints `PASS|FAIL|SKIP|INFO <scenario> text` (counts and states) and `DETAIL` lines (ids; send these to syslog, never to a public log).
- `test_plex_e2e.py` is a unit test against a fake Plex (`python3 -m unittest test_plex_e2e`, sandbox or CI only).
- `rearm_try_row.py` (in the tiering container) retires a consumed try row and picks a new one. Its header says what it
  writes and how to put it back. Without `REARM_APPLY=1` it stops before the first search; with `REARM_VERDICT_ONLY=1` it
  only says what it would do with the old try row (`old try row verdict: retire|keep|abort|none`).
- `offload_try_row.py` (in the tiering container, only while the runner is paused) offloads the try row now through the
  runner's own single-demote code, so a used row is cold again without waiting for a night. Its header lists the rules
  that still apply (the allowlist, the glacier gate, the full qualify) and the three that do not (the hot set, the rules
  of a pass, the night record outside the window). Without `OFFLOAD_APPLY=1` it stops after its checks.
- `llm_shadow_check.py` (in the arr-webhook container) is scenario L, read-only.

Scenarios run only on the real server, through runner jobs. They are never run in CI and never against made-up data.

## Scenarios

| id | what | needs | try row after |
|----|------|-------|---------------|
| up | player is listed by the server with `playback`, proxied command answers | player started | unchanged |
| A | play the try row, then playMedia the same file at the same offset | player | whole (if it was offloaded) |
| B | `--switch-live <id> --check` during the play, read-only | player | unchanged |
| I | control port closed: player left alone, no restore | player | unchanged |
| C | whole-file download of the offloaded try row via the part endpoint: want events, promote, SHA-256 equals the manifest | offloaded try row | whole |
| D | the release cannot be fetched (the row is failed by hand) and nothing has taken its place: a play past the head waits, gets no zero-filled bytes, and its session does not end | substitute PR, offloaded try row | offloaded (put back) |
| G | nothing qualifies: the real search runs, every candidate is dropped (G sets a run-time tolerance no file meets). Check 7 | substitute PR, offloaded try row | offloaded (put back) |
| E | the planned alternative takes the row's place during the play. Checks 1 to 6 | substitute PR, a row with a planned alternative | a new offloaded row |
| F | no planned alternative: a live indexer search finds the copy. Checks 1 to 6 | substitute PR, a row without a planned alternative (the one E leaves) | a new offloaded row |
| H | the same switch while the player is paused. Checks 1 to 6 | substitute PR | a new offloaded row |
| N | the row a substitute left is a normal row: the live runner builds its hash, then promotes it, while the play goes on. Check 5 | a substituted try row, the runner running | whole |
| fail, unfail | steps for a job: mark the try row failed by hand (so a live runner fetches nothing), and undo it | offloaded try row | failed / offloaded |
| P | Plex's own tasks: media analysis of the item, then a scan of its folder. No reader may ask for the whole file; the row stays offloaded; Plex keeps the item under the same key | offloaded try row | offloaded |
| R | the arr refreshes and rescans the item: it still lists the same file at full size, the link is still ours, nothing is fetched | offloaded try row, Radarr | offloaded |
| audit | every row that is not whole has its link, stub and manifest; no manifest lacks a row | nothing | unchanged |
| S | seek far past the head, back to the middle before the first fetch point, back into the head, forward again: each time the play goes on | offloaded or promoting try row, player | whole |
| W | while the watched file is fetched, no demote starts (read-only; says whether it ran inside the window with a demote pending). Run it beside S with `E2E_ATTACH_S` set: it then watches S's play and starts none of its own | player | whole |
| M | two streams at once: the player plays while a second client reads 64 MiB elsewhere in the same file; with `E2E_SECOND_ROLE` a second file too | player | whole |
| K | switch the audio track, turn on an embedded and an external subtitle during a play; the selection found is put back | player, a file with the tracks | whole |
| Z | pause for `E2E_PAUSE_S` (default 960 s: past the watched window of 600 s and the 900 s after which a want or a waiting read is given up), resume at the same place | player | whole |
| T | server transcode pulled as an HLS client: a forced lower bitrate (video re-encoded), then another container with the streams copied | nothing (no player) | whole |
| L | `llm_shadow_check.py`: the LLM layer is in shadow mode and every decision written during the run is a shadow row | arr-webhook | unchanged |

### Parity scenarios (`parity.py`)

Each runs the same check on the offloaded try row and on a local control title of the same container and video codec,
and prints both side by side with a verdict: `parity` (PASS), `offload-worse`, `both-fail` or `control-worse` (all FAIL;
a broken control proves nothing). The control is `E2E_CONTROL_RK` (a rating key) or a `control` entry in pick.json whose
row is whole; a control of another family is refused with a SKIP. The module is registered by `_load_extras` in
`plex_e2e.py`; a job that pipes the harness through stdin puts `parity.py` in the container and sets `E2E_PARITY_FILE`.
Unit tests of the pure logic: `test_parity.py` (CI workflow `e2e-harness`).

Every scenario but arr-orphans also runs on an episode as `<id>-episode` (for example `parity-seek-episode`). The episode
variants read their own pick.json roles: the offloaded episode try row `try_episode` (`E2E_EPISODE_TRY_ROLE`), the
control `control_episode` or `E2E_CONTROL_EPISODE_RK`, and the disposable test row `arrtest_episode`
(`E2E_ARR_EPISODE_ROLE`); a missing role is a SKIP that names it. None is movie-only. On a short episode, seek SKIPs under
10 minutes, and first-frame and replace-during-play SKIP when the local head and tail leave no remote middle.

Every scenario that changes watched state puts it back: it is snapshotted before the run (viewCount, viewOffset, lastViewedAt) and restored in a `finally`, each call's HTTP status is checked and the state is read back. A state that cannot be put back exactly (Plex has no call to set lastViewedAt, so a title watched before can differ there) is a FAIL. A play of the title that the sandbox player still holds is stopped first (a killed run stops no player, and a stop may not take); nothing is put back under a play that cannot be stopped (a FAIL, and the undo stays for the next run). A read-only scenario (parity-scan-intact, -thumbs-markers, -download-original, -download-transcoded) never puts anything back: a change found after it is an INFO. parity-directplay, -transcode, -resume, -two-streams and -first-frame report SKIP on a whole try row, since nothing of it is remote; a control that is not whole (state DB row, or a link as its library file) is refused with a SKIP. A scan that cannot be shown to have run, or a fetch check without visible tierfs events, is a SKIP, and ffprobe or ffmpeg missing for the transcoded download is a SKIP.

An undo that changes what the account holder sees (watched state, progress, the audio or subtitle stream chosen) is
sent only on proof that the harness made the very change it finds, in a run's own cleanup and in a replay alike. When a
change happened is never proof. The proof is one of:

- the state is the one the harness wrote into its pending-undo record right after its own call (a scrobble, an
  unscrobble, a resume point), read back from Plex;
- the state is where the harness's own play left it: noted just before the sandbox player is stopped, only while the
  state is at the player's position and no other player plays the title, and at most 60 s further on after the stop;
- the title was watched to its end (the count rose, no resume point) and the server's history gives every completed view
  of it since the record was written, for this account, to a harness device (the sandbox player or an `e2e-` client),
  at least as many as the count rose by;
- for a selection: the stream selected now is the one the harness chose (written to the record before it chose it).

Without proof, or when a source of it cannot be read (the item, the session list, the history, the device list), nothing
is sent, the record stays, and the line is a FAIL whose reason starts `needs owner`, with what to do; the run ends
non-zero and the next run stops at the same record (exit 3) until the owner has dealt with it. Then either the state is
as found again (mark the title unplayed, pick the stream wanted) and the next run clears the record, or
`discard-undo <key>` drops it. The sandbox player is not stopped either while the title's state is not its own play's:
a stop makes the player send its position, which would overwrite a resume point the account holder set elsewhere. A run
killed by SIGKILL in the seconds between a change and its note leaves a change with no proof: that one needs the owner
too.

What cannot be put back at all: Plex stores an audio or subtitle choice as the account's own lasting preference for
that file, and no Plex API clears a stored choice. The harness selects the stream that was selected before (so playback
is the same), but the title then carries a stored choice where it may have had none, and it no longer follows a later
change of the account's default languages. This applies to the titles parity-audio and parity-subtitle run on (the try
row and the control). The clean fix is to run the harness with the token of a dedicated Plex Home (managed) user, so the
stored choices and the watched state it changes belong to that user and never to the owner; creating that user is the
owner's decision and nothing here does it. Short of that, keep these two scenarios to titles kept for testing only.

A kill (the watchdog's SIGTERM, a closed `docker exec`) runs every cleanup step, each in its own try, so a step that
raises (even a second kill, or a kill inside the report of a failed step) does not skip the steps after it. A SIGKILL
runs nothing, so nothing leans on that: each change that has an undo (the watched state, an audio or subtitle selection,
the written subtitle file, the download queue item, the replace's moved link and the arr's record of its file) is written
to `E2E_PENDING_UNDO_FILE` (default `/state/sync-test/e2e-pending-undo.json`) before it is made. One routine per kind of
record undoes it, for the scenario's own cleanup and for the next run's replay alike: it looks at what is there and does
only what is left, so it can run again after a kill at any point, any number of times. A record is cleared only once its
undo is read back from the real thing: the watched state from Plex; a removed subtitle once Plex no longer lists its
stream; the link once it has its original name and no other, the arr lists that path with no rescan or rename of the item
still queued, the arr's record of the file is as it was, and Plex lists that one file. Every run of `plex_e2e.py`,
built-in scenarios included, replays what is left before anything else and stops (exit 3, `RESTORE FAILED`) when one
cannot be replayed, or when records are pending and `parity.py` cannot be loaded to replay them. A kill during the replay
ends it: the records not yet replayed stay for the next run. One run at a time: `plex_e2e.py` holds an exclusive lock
(`<pending-undo file>.lock`, which it only needs to read) for the whole run, and a second run prints `BUSY` and exits 4
before it replays or runs anything, so it never undoes the live run's changes. The records are written only under that
lock: a run that cannot take it writes, replays and drops none (so it makes no change that needs an undo, and exits 3 if
records are pending). `plex_e2e.py pending-undo` lists the records (key, kind, age; the ids on `DETAIL` lines) and replays
nothing; `plex_e2e.py discard-undo <key>... | all` drops records unreplayed, once what they undo was put right by hand
(`all` moves an unreadable file aside as `<file>.discarded-<time>`; it removes no file, and says when a dropped subtitle
record's file is still on disk).

Nothing is scanned or rescanned while tierfs is not healthy, so what needs a scan waits: the subtitle file a run wrote
stays (with its record) until a run can delete it and have Plex scan the folder, and a record is never cleared on a
delete without that scan. A subtitle file is deleted only when it is the one written: a regular, small file holding the
harness's cue, with the inode recorded when it was written. A queue record goes only when its item is shown gone (its
DELETE answered 2xx, or a read of it answers 404); a run killed before the item id was recorded removes every item the
queue lists. An audio or subtitle selection is only sent when it differs (each one is stored as the account's own
preference for the file), and only over the stream the harness chose. A removed subtitle's record goes once Plex no
longer lists the stream the run saw for it (the stream's id is in the record); a subtitle someone else added in the
meantime is not waited for. A record whose run never saw the stream waits until no new stream is listed that can be the
written file's (by the file it names, else its language and codec).

Each scenario ends within `E2E_PARITY_CAP_S` (900 s; the offload side gets 55 % of it, the control the rest) and prints
PASS or FAIL lines (INFO for a line that compared nothing, or an optional feature both sides lack), its runtime, and the
row state at the start and the end. Two run longer on purpose. parity-download-transcoded has `E2E_TDL_BUDGET_S`
(1800 s): the server transcodes the whole title before a phone may fetch it, and a two-hour film at five times real time
takes 24 minutes. parity-replace-during-play in upgrade mode waits for the arr's own release download (up to
`E2E_ARR_UPGRADE_WAIT_S`, the play paused meanwhile) on top of its 840 s play budget.

| id | what | needs |
|----|------|-------|
| parity-watched | part play, stop: view offset, continue watching, On Deck, mark watched, mark unwatched. The watched state found is put back | player, control |
| parity-audio | audio track switch during a play: the player takes the command, the server shows the new track (with the part update a client sends when the command alone does not show it), the playing session lists the new audio stream (when the server's selection only changed after the harness's own part update, this player proof is required, else the step is a SKIP), the play goes on, the position is kept; SKIP when a title has one audio track | player, control, both with 2+ audio tracks |
| parity-subtitle | an external subtitle already beside the title is selected by part PUT, fetched (a renderable payload) and played with; nothing is written and the selection found is put back. Without one, a `.en.srt` is written beside the library link, picked up by a refresh, selected, served, played with, and removed (only the file it created, never overwriting) | player, control; without an existing sidecar, both folders writable from the container |
| parity-seek | seeks to `E2E_SEEK_POINTS` (default 5 points), pauses, compares reported with target within `E2E_SEEK_TOL_MS` (default 5000) | player, control |
| parity-directplay | a play started 90 s before the end of the local head: time to a moving picture, the server's decision is direct play, the session reads the library part, 120 s of film, the longest stall (offload-worse when it starts or stalls 15 s longer than the control) | player, control |
| parity-transcode | a server transcode as Plex Web pulls it, at `E2E_TRANSCODE_KBPS` (2000), starting 96 MiB past the local head (the control at the same fraction): started, 3 segments and the time to the first, video re-encoded (optional), the segments' bitrate | control (no player) |
| parity-resume | a resume point stored past the local head (as Continue Watching resumes): the play starts there and goes on, at the stored position; the watched state found is put back | player, control |
| parity-two-streams | the player plays from a minute in while a second client reads 64 MiB at 40 % of the same file: the player is sampled every 3 s through the read (no stall over 30 s, no jump back, film at half the wall pace or better), the reader gets every byte, none zero-filled, equal to the local file (the offloaded one once its fetch made it whole) | player, control |
| parity-first-frame | seconds from playMedia to a moving picture (the player's own timeline, else the server session) for a cold start in the remote middle and for a start in the head, each within `E2E_FIRST_FRAME_S` (15 s); the measured value is on the line | player, control |
| parity-ondeck | progress stored at 30 %: view offset, On Deck, Continue Watching, the section's On Deck; on an episode, the next episode is on deck once this one is watched. No play; the watched state found is put back | control |
| parity-scan-intact | a Plex scan of the item's folder: the item keeps its key, part, size, duration, match and watched count, no duplicate appears, and no want or promote follows | control |
| parity-thumbs-markers | read-only: credits markers, intro markers (episodes), preview thumbnails (a BIF whose first image is a JPEG) and the poster, each only where the server prefs say Plex makes it | control |
| parity-download-original | a client's Download of the original file. The try row is downloaded whole (the only way to compare it with its source SHA-256, and a full read from Usenet on every run; the rate and the time needed are printed when it does not finish); the control by its first 256 MiB against its local file. A whole row is also hashed whole against its recorded SHA-256 (a zero-filled middle fails); a whole row with no recorded hash is sampled past its head, in the middle and at the end for zero-filled blocks | control |
| parity-download-transcoded | a phone's Download at 720p and `E2E_TRANSCODE_KBPS` through the download queue: queued, transcoded (progress every minute), delivered, the asked-for format (ffprobe: duration, height, bitrate, audio), decodes end to end (ffmpeg: every keyframe and the last 30 s); the queue item is removed. Offload side only unless `E2E_TDL_CONTROL=1`; SKIPs when the server has no download queue or the temp folder (`E2E_TDL_DIR`) lacks room | free space for one transcoded copy |
| parity-replace-during-play | off unless `E2E_ARR_LIFECYCLE=1`, on the disposable test row. A play runs in the local head while the file is renamed by the arr (when it lists a pending rename), moved to a new name in the same folder (then the arr rescans), or upgraded (`E2E_REPLACE_MODE`: auto, rename, move, upgrade); then it seeks 60 s past the head and must go on without a restart (a fresh play is tried as a diagnostic when it does not). Then: same item, one item, watched state, markers and match kept, Plex lists the new name, the old one is gone, and the row follows the new name (rename, move) or is retired (upgrade). A rename that leaves the name unchanged is a FAIL. The move never replaces a file at the new name (a second name is made, then the old one goes). The rename and the move are undone in a `finally`, and by the next run after a kill: the pending record names the arr item by its arr, ids and identity (tmdb/imdb, or the series' tvdb with season and episode), never by a path, since the arr lists the new path once it follows. The link goes back to its original name only when the arr answers, still shows that identity, and tierfs is healthy (otherwise nothing is moved and the record waits); then the arr rescans when it lists another path, its record of the file (quality, release group, monitored) is compared with the snapshot and put back whatever path it listed, and Plex scans the folder. When that cannot be shown it prints `RESTORE FAILED row <id>` and exits non-zero. An upgrade cannot be undone, and an upgrade SKIP says that the search it started is not cancelled | player, arr, disposable offloaded row |
| arr-rename, arr-upgrade, arr-delete | off unless `E2E_ARR_LIFECYCLE=1`; run on the pick.json entry `E2E_ARR_ROLE` (default `arrtest`; `arrtest_episode` for the episode variants), which must say `"disposable": true`. Rename needs a pending rename in the arr; upgrade needs a better release (one real download, waits `E2E_ARR_UPGRADE_WAIT_S`); delete goes through Plex and only runs on an offloaded row whose library path is our link with no real local file. Each checks tiering.db, stub, manifest and link, that no real local file was removed, and that the orphan cleanup removed nothing inside its grace | arr, disposable offloaded row |
| arr-move-follow | off unless `E2E_ARR_LIFECYCLE=1`, on the disposable test row, and only with the runner RUNNING (SKIP while it is paused, as every other parity step runs it). The test row's link gets a new name in its folder and the arr rescans; the row's library path must follow within 300 s with an `l_moved` event. The move is undone (link, arr record, Plex shown back) and the row must follow back. Each move waits for the end of a runner pass, so the arr's rescan lands between two passes (a lookup made before the arr lists the new path is not made again for an hour). In parity-replace-during-play, "row follows" is INFO while the runner is paused; this step is where it is judged | nothing |
| arr-orphans | read-only: every "L replaced" row inside its grace still has stub and manifest | nothing |

These three arr steps carry out the plan below; they cannot be undone, so they are never part of a default run.

D to H and N skip unless `E2E_SUBSTITUTE=1`. Never run `--switch-live` without `--check` except on the try row.

## The live substitute: what "the viewer does not notice" means

When the release behind an offloaded file cannot be fetched back, the next best copy takes its place. D, G, E, F, H and N
check that on the real stack. Nothing is made up: the release is made unobtainable the way the owner does it
(`runner --mark-failed <id>`: the row is failed, so nothing fetches it), the real player plays it, and the by-hand
`runner --switch-live <id>` runs. That command and the automatic switch are one code path (`Runner._switch`), so the
scenarios exercise the code a viewer hits. The numbered checks, as the scenarios print them:

1. The play goes on: the session moves to the new file, the picture moves again, and the time from the start of the
   switch to that moment is printed and must be inside `E2E_SWAP_BUDGET_S` (900 s, the wait tierfs gives a read before
   it fails). The server may not lose the session for longer than `E2E_GAP_S`. In D, with no copy yet, the play waits.
2. Plex keeps the item: the same rating key, one media with one part of the new size, nothing reported missing, the
   watched count, the match and the play position kept, and no second item for the title.
3. The arr keeps its file: after its rescan it holds a file of the new size in the same folder, with nothing queued,
   no new grab in its history and no cutoff newly unmet.
4. The pick is the same cut: the run times of both files (from their first bytes) agree, the first sound track has the
   same language, Plex's own analysis of the new file agrees on both, and the picture height is printed (equal or
   better is preferred). Every dropped candidate carries its reason (counts on the PASS line, titles on DETAIL).
5. The new row is a normal row: offloaded on another release, no full local copy, its link in place, the old row
   retired; then (N) a SHA-256, a final manifest, and a promote like any row.
6. Only the owner is told: the alerts file has the `auto_switch` line for the row and nothing else about it.
7. With no candidate (G): exit 1, a `substitute_failed` event with the reasons, an `auto_switch_no_restore_path` alert,
   and the row, its manifest, its stub, its link, Plex's file and the arr's record all as they were. The player is left
   waiting on its file.

Order, on one offloaded try row: D, G, E, H with the runner paused (a paused runner cannot fetch the file back between
the steps), then `fail`, un-pause, F and N with the runner running. E uses the planned alternative; the row it leaves
has none, so H and F search live. A later switch may pick the release the first one left: any release that passes
check 4 is a valid pick. Each of E, H and F retires a row; the rows E and H leave are retired before anything read
them in full, and only the last one is hashed and promoted. `E2E_SUB_MAX` (3) caps the substitutes in 20 hours.

## One fetch per try row

Any play, sync or transcode of the offloaded try row starts one fetch of the whole file (a promote), and the file then
stays whole for 60 days. So one offloaded try row serves, in this order:

1. P, R and audit: they read only and must leave it offloaded (a FAIL here means a background reader fetched the file).
2. one of: C, or one of D to H, or the play group S W M K Z (they share the one fetch; each prints the row state it
   started on, and a run on a whole row says that it proves the Plex side only), or T from cold.

The parity scenarios on the same terms. parity-ondeck, parity-scan-intact and parity-thumbs-markers fetch nothing (they
belong in step 1; scan-intact fails when its scan fetches). Each of these starts the one fetch of the offloaded row, so
only the first after a re-arm runs from cold: parity-directplay, parity-transcode, parity-resume, parity-two-streams,
parity-first-frame (needs the middle not yet fetched: run it first), parity-download-original (reads the whole file),
parity-download-transcoded (the server reads the whole file to transcode it), and parity-replace-during-play (on the
disposable test row, not the try row). parity-watched, parity-audio, parity-subtitle and parity-seek play too, and join
the play group. The episode variants use the episode try row, which has its own single fetch.

Only the first scenario after a re-arm starts on the offloaded row. S goes first because it needs the middle not yet
fetched; the others then run during or after the fetch. T may also run right after the play group without a new row:
it then proves a transcode during or after the fetch. For Z or T from cold, the row must be cold again (one fetch each).
After step 2 the row is whole. Either run `offload_try_row.py` on it (with the runner paused: it is offloaded again within
minutes), or run `rearm_try_row.py` and wait for the runner's nightly window to offload the new row.

Never play a try row between its re-arm and its first demote: the runner keeps a played row whole for the idle window, so
that row would never be offloaded. The re-arm retires such a row like a consumed one. The scenarios that play (A, I, C,
S, W, M, K, Z, T) belong on an offloaded row, or on a used one that is about to be retired.

What each costs on Usenet: P, R, audit, L, up, A on a whole row, B, I, D, fail, unfail: nothing. C, the play group and
T from cold: one fetch of the try file each (count it against the nightly re-download budget). G: one search per
indexer and up to 3 NZB grabs (the first bytes of each candidate, nothing more). E: the planned alternative's NZB is
already kept, so no search and no grab. H and F: one search per indexer and 1 to 4 grabs each. A switch itself reads
only what the player reads; the two reads of the whole file come afterwards, for the last row only (N: the hash build,
then the promote). `offload_try_row.py`: what one nightly demote costs (one search per indexer, the grabs of the restore
path, one read of the whole file). A re-arm: up to 6 searches and 3 NZB grabs, no article download.

## What should happen, per use

- Plex transcode (T): the transcoder is a stream reader like a play. Its first read asks for the file, the fetch starts at
  the position it reads, segments come once those bytes are there, and the file ends whole.
- Seek (S): a seek past the head moves the fetch to the new position; a seek back before the fetch point moves it back.
  The viewer waits, then the play goes on. No read error, no zero-filled data.
- Pause (Z): the fetch goes on while paused; after the resume the play continues at the same place, also when the file
  became whole in between (the open file must survive the swap back to a plain file).
- Two streams (M): both readers get their bytes; neither starves the other.
- Plex's own tasks (P): the scanner and analysis jobs are background readers. They read the local head and tail, or the
  middle straight from the remote, and never fetch the whole file. Intro, credit and preview-thumbnail runs are the same
  reader class by design, but Plex has no per-item trigger for them and a library-wide run would touch every item, so
  they are not started here; P only reports whether the item already carries their results.
- Arr refresh and rescan (R): the arr sees a file of the full size at the same path and does nothing.
- Tracks (K): a track switch in direct play needs no new bytes. An external subtitle is its own small file and is never
  offloaded. Nothing is fetched beyond what the play fetches.
- Demote window and movers (W): while a watched file is fetched, the runner starts no demote. The job prints the
  glacier mover's state beside it (it must yield while Plex is busy).
- LLM layer (L): no decision kind is about a play and the tiering runner never asks the layer, so a play adds no
  decision. What is proven: shadow mode is on, and every row written during the run is a shadow row.

## Arr rename, delete and upgrade: a written plan, not a scenario

These change or replace a real library file, and they cannot be put back, so they are not automated here.

- Rename. The arr renames the link, tierfs is not touched. The row keeps the old path until the next nightly register
  adopts the new one. Until then the runner cannot promote the row, so a play past the head would wait and then fail,
  and the new path is outside the allowlist. A rename cannot be undone through the arr (its naming format decides).
  Plan: only when the arr itself lists a pending rename for the try item, apply it by hand in the arr in the evening,
  run `audit` (it must show one "link missing" row), let the nightly register run, run `audit` again (clean), then
  re-arm, because the allowlist still names the old path.
- Delete. The arr removes the link (or moves it to its recycle bin, which copies the whole file out of tierfs first).
  The row is then only reported (`l_missing`); its stub and manifest stay. Plex drops the item. Plan: do not test on a
  library file. To see the result, read `audit` after the next natural delete of an offloaded item.
- Upgrade. The arr downloads a better release (one real download) and replaces the link with the new file. The row goes
  to failed with the note "L replaced"; its stub and manifest are removed after the orphan grace. Plan: no forced
  upgrade. After the next natural upgrade of an offloaded item, `audit` must show the row under "L replaced" and, after
  the grace, no stray manifest.

`audit` is the check that nothing is left dangling in all three cases. It does not walk the library, so it cannot see a
link whose row is gone.

## Limits of this player

It is mpv, not the Plex app. It does not exercise the app's own buffering, transcode decision, offline sync or error screens.
mpv gives up on a stream that sends nothing for 60 s (its network timeout). A FAIL in S or Z that says the session is
gone means the fetch took longer than this player waits; a phone or TV app has a limit of its own.
T pulls the transcode as an HLS client (the requests Plex Web makes). The server side is real; no app decodes it.

## Needs a human with a real phone or TV app

1. Start a movie from the try row in your own app; later switch it live and watch for a freeze longer than a few seconds or a restart from 0.
2. Pause, wait, resume across a switch.
3. Seek far ahead (past the head) while the file is offloaded, in the app (S proves it on mpv): it should wait, then play, not error.
4. App Download of an offloaded item (offline sync): completes, plays offline.
5. Casting from the app to a TV during a switch; a TV app that refuses remote control is left alone.
6. Subtitles and audio track selection survive a switch (K proves the selection during a plain play).
7. A transcode the app itself asks for (cellular quality, an unsupported codec), and a track switch during it.
