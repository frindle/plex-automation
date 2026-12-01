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
| D | bad chunk ahead of the play position: EIO or stall, never bad bytes; the trigger fires | substitute PR | used |
| E | planned alternative live: player moves to the usenet substitute, offset keeps advancing, no full local copy, row carries the new release | substitute PR | used |
| F | planned alternative dead: unplanned release found by a live search | substitute PR | used |
| G | no alternative: player left alone, alert raised (simulated, nothing real broken) | substitute PR | used |
| H | the same switch while paused | substitute PR | used |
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

D to H skip unless `E2E_SUBSTITUTE=1`. Never run `--switch-live` without `--check` except on the try row.

## One fetch per try row

Any play, sync or transcode of the offloaded try row starts one fetch of the whole file (a promote), and the file then
stays whole for 60 days. So one offloaded try row serves, in this order:

1. P, R and audit: they read only and must leave it offloaded (a FAIL here means a background reader fetched the file).
2. one of: C, or one of D to H, or the play group S W M K Z (they share the one fetch; each prints the row state it
   started on, and a run on a whole row says that it proves the Plex side only), or T from cold.

Only the first scenario after a re-arm starts on the offloaded row. S goes first because it needs the middle not yet
fetched; the others then run during or after the fetch. T may also run right after the play group without a new row:
it then proves a transcode during or after the fetch. For Z or T from cold, re-arm again (one night and one fetch each).
After step 2, run `rearm_try_row.py` and wait for the runner's nightly window to offload the new row.

Never play a try row between its re-arm and its first demote: the runner keeps a played row whole for the idle window, so
that row would never be offloaded. The re-arm retires such a row like a consumed one. The scenarios that play (A, I, C,
S, W, M, K, Z, T) belong on an offloaded row, or on a used one that is about to be retired.

What each costs on Usenet: P, R, audit, L, up, A on a whole row, B, I: nothing. C, the play group, T from cold, D to H:
one fetch of the try file each (count it against the nightly re-download budget). F adds one live indexer search.
A re-arm: up to 6 searches and 3 NZB grabs, no article download.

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
