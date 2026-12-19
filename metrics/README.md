# media-metrics

Stdlib-only Python collector that writes media/Plex metrics to InfluxDB v2. It runs on Unraid as its own compose
project; `update.sh` and `COMPOSE_FILE` do not touch it.

```
cd <plex-automation dir>
docker-compose -f docker-compose.metrics.yml -p media-metrics run --rm media-metrics python main.py --once --dry-run
docker-compose -f docker-compose.metrics.yml -p media-metrics up -d --build
```

`--once --dry-run` runs every configured source once and prints, per measurement, the point count and the distinct tag
and field keys (never values). It writes nothing, not even state. `--once` alone runs once and flushes.

## Config

* `.env` of plex-automation (read via `env_file`): `RADARR_API_KEY`, `SONARR_API_KEY`, `PLEX_TOKEN`,
  `TIERING_RADARR_URL`, `TIERING_SONARR_URL`, `TIERING_PLEX_URL` (a `METRICS_*_URL`, then `RADARR_URL` etc., also work),
  `DELUGE_PASSWORD` plus `METRICS_DELUGE_URL` or `DELUGE_URL` (seedbox Deluge, for `complete_to_land_min`), and later
  `SABNZBD_URL` / `SABNZBD_API_KEY`.
* `/mnt/user/appdata/media-metrics/influx.env` (created by the deploy job; override the path with `METRICS_INFLUX_ENV`):
  `INFLUX_URL`, `INFLUX_ORG=home`, `INFLUX_BUCKET=metrics`, `INFLUX_TOKEN`. Without `INFLUX_URL`/`INFLUX_TOKEN` the
  container idles (one log line).
* Mounts (compose variables, with defaults): state `METRICS_STATE_HOST` (`/mnt/user/appdata/media-metrics/state`, writable);
  `METRICS_DOWNLOADS_HOST` (`/mnt/user/data/Downloads`, ro); `METRICS_DRKIT_HOST`
  (`/mnt/user/appdata/homelab-runner/dr-kit`, ro, for `grab-sync.tsv`); `METRICS_TIERING_HOST`
  (`/mnt/cache/appdata/tiering`, ro; the tiering container's `/state`).

A source whose env vars or mounts are missing logs one line (variable names only) and is skipped; the process keeps
running. Logs carry counts only, never titles, paths, hashes, URLs or keys.

## Conventions

Line protocol over `/api/v2/write`, ns precision; one fixed type per field (ints `i`, floats float); slot timestamps
floored to the interval (rewrites are idempotent); new points go to a bounded on-disk spool (`state/spool`, 16 MiB)
before the flush, flushed oldest first with backoff. Tags are low-cardinality only; never a title, path, hash or
downloadId.

## Measurements

| measurement | every | tags | fields |
|---|---|---|---|
| `media_grab` | 5 min | app, protocol (usenet/torrent), indexer, client, quality, resolution (2160p/1080p/720p/sd/unknown), freeleech (1/0, `G_Freeleech` only), outcome (imported/failed/pending) | `size_bytes`, `release_to_grab_min`, `grab_to_import_min` |
| `media_arr_state` | 5 min | app; per-combination points add status, state | `queue_items` (per status/state); `queue_total`, `stuck`, `missing`, `cutoff_unmet` (untagged-by-state point) |
| `media_sab` | 1 min | none | `speed_bps`, `queue_bytes`, `queue_items`, `paused`, `connections`, `failed_24h`, `repaired_24h` |
| `media_sync` | 5 min / 30 min | app (ledger points, when known); folder (size points) | ledger: `landed`, `grab_to_land_min`, `complete_to_land_min`; sizes: `size_bytes`, `files`, `partial` |
| `media_plex` | 1 min | none | `streams`, `direct_play`, `direct_stream`, `transcode`, `bandwidth_kbps` |
| `media_release_lag` | 15 min | type (movie/episode), resolution (2160p/1080p/720p/sd/unknown), freeleech (1/0) | `lag_s`, `lag_any_res_s`, `usenet_minus_grab_s`, `grab_minus_publish_s` (omitted when null); `on_usenet_same_res`, `on_usenet_any_res` (0/1); `arr_item_id` |
| `media_offload` | 15 min | state (per-state points) | `files`; `offloaded_gb`, `restore_count/_24h`, `redownload_count/_24h`, `stream_fail_count/_24h`; `gb` per state; `<kind>_24h` for promote_start, promoted, stitched, failed, restore_failed, promote_short_read, promote_short_remote, promote_read_error, promote_unreadable_remote, promote_stub_damaged, promote_stub_unrepairable, lost_exact_file, lost_restore_failed; `free_gb` (cache disk), `check_age_s`, `stat_ok_age_s` (oldest check among offloaded rows); tag `encoder` (libx265, nvenc, qsv, copy, other): `stitch_pieces_24h`; `stitch_min_x_realtime_24h` (slowest live-rebuild piece) |
| `media_tierfs` | 1 min | none | tierfs counters/gauges as `tierfs_*` minus the prefix (`bytes_local_total`, `wait_reads_total`, `active_streams`, ...); `wait_count`, `wait_sum_s`, `wait_over_<b>s` (player waits longer than b s = viewer pauses), `ttfb_count`, `ttfb_sum_s` |

* **media_grab**: radarr/sonarr `/api/v3/history`, events grabbed / downloadFolderImported / downloadFailed, joined on
  downloadId. Time = grab time plus a stable sub-second offset hashed from the downloadId. The first run backfills all
  history; after that the last history id per app and the unresolved grabs live in `state/state.json`. A grab is written
  once resolved, or as `outcome=pending` 14 days after the grab if it never resolved (so the `outcome` tag never leaves
  a stale duplicate series). `release_to_grab_min` needs the release `publishedDate` in the grab event. Compare
  `release_to_grab_min` by `protocol` to see whether Usenet or torrents get things first.
* **media_arr_state**: stuck = tracked status warning, or importPending older than 1 h (by queue `added`).
* **media_sab**: SABnzbd `mode=queue` (speed from `kbpersec`, `mbleft`, `noofslots_total`), `mode=fullstatus`
  (`connections` = sum of each server's `serveractiveconn`; omitted if the API does not return it) and `mode=history`
  (last 500 slots; `failed_24h` = status Failed in the last 24 h, `repaired_24h` = a Repair stage-log action starting with
  "Repaired"). Not available from the API: live per-server connection limits, so there is no utilisation ratio.
* **media_sync**: `grab-sync.tsv` is `hash, epoch-landed, path`; the path is never read into a point. `grab_to_land_min`
  joins the hash to the arr grab time (torrent grabs only); `complete_to_land_min` uses Deluge `completed_time` when
  `DELUGE_PASSWORD` and a Deluge URL are set. Folder sizes sample the top-level folders of Downloads (fixed names such as
  Complete/Incomplete; names that look like a release are skipped) every 30 min at low CPU and IO priority, with a
  timeout (`METRICS_DU_TIMEOUT`, default 900 s; `partial=1` when hit).
* **media_plex**: `/status/sessions`; direct play = no TranscodeSession, transcode = video decision transcode, direct
  stream = a TranscodeSession that copies video. Bandwidth is the sum of Session bandwidth (kbps).
* **media_release_lag**: reads `<dir>/<YYYYMMDD>.jsonl` (env `METRICS_RELEASE_TIMING_DIR`, default
  `/tiering/release-timing`; a missing dir yields nothing and is retried every run). A file is re-read only when its
  mtime or size changes (kept in state). Tag values outside the allowed sets become `unknown`; `arr_item_id` is a field,
  never a tag. Time = row `ts` plus a stable offset hashed from type, item id and ts, so re-reads rewrite identical
  points. Lines that are bad JSON or lack `ts` / `grab_minus_publish_s` are skipped and only counted in the log.
* **media_offload**: read-only sqlite of the tiering runner. Env var `TIERING_DB`, set to `/state/tiering.db` in the
  tiering container (no code default; it must be set); the host dir is `TIERING_STATE_DIR` (`.env.example`:
  `/mnt/cache/appdata/tiering`). Opened `file:...?mode=ro` (uri), falling back to `immutable=1`. `files.state` counts,
  `offloaded_gb` = sum of `files.size` where state is offloaded. `restore_count` = `events` kind `restore_done`,
  `redownload_count` = kind `redownload_requested`. There is no AltMount "stream failure" counter in the db: the
  closest recorded signal is the `bad_chunk` event (tierfs read hit a bad chunk), reported as `stream_fail_*`.
* **media_tierfs**: tierfs serves /metrics only on the tiering container's loopback, so `offload.supervise` copies it to
  `tierfs-metrics.prom` next to the tiering db every 60 s (needs the tiering redeploy); the collector reads it from
  `/tiering` (`METRICS_TIERFS_PROM` overrides) and emits nothing when it is missing or older than 5 min. Counters are
  totals since tierfs started and reset on a restart: graph them with `non_negative_derivative`, not raw.
