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

## Scenarios

| id | what | needs |
|----|------|-------|
| up | player is listed by the server with `playback`, proxied command answers | player started |
| A | play the try row, then playMedia the same file at the same offset | now |
| B | `--switch-live <id> --check` during the play, read-only | now |
| I | control port closed: player left alone, no restore | now |
| C | whole-file download of the offloaded try row via the part endpoint: want events, promote, SHA-256 equals the manifest | offloaded try row |
| D | bad chunk ahead of the play position: EIO or stall, never bad bytes; the trigger fires | substitute PR |
| E | planned alternative live: player moves to the usenet substitute, offset keeps advancing, no full local copy, row carries the new release | substitute PR |
| F | planned alternative dead: unplanned release found by a live search | substitute PR |
| G | no alternative: player left alone, alert raised (simulated, nothing real broken) | substitute PR |
| H | the same switch while paused | substitute PR |

D to H skip unless `E2E_SUBSTITUTE=1`. Never run `--switch-live` without `--check` except on the try row.

## One-shot try row

Any play or sync makes a file whole (promote) and it stays whole for 60 days. So the offloaded try row serves exactly one of C or
D to H. After it, pick and offload a new try row (as job 0335 does) before the next one. A and B work on a whole row too.

## Limits of this player

It is mpv, not the Plex app. It does not exercise the app's own buffering, transcode decision, offline sync or error screens.

## Needs a human with a real phone or TV app

1. Start a movie from the try row in your own app; later switch it live and watch for a freeze longer than a few seconds or a restart from 0.
2. Pause, wait, resume across a switch.
3. Seek far ahead (past the head) while the file is offloaded: it should wait, then play, not error.
4. App Download of an offloaded item (offline sync): completes, plays offline.
5. Casting from the app to a TV during a switch; a TV app that refuses remote control is left alone.
6. Subtitles and audio track selection survive a switch.
