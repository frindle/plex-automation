# Plex database offsite backup

`plex-db-r2.sh` is a nightly Unraid User Script that copies Plex's library database offsite, encrypted, without stopping Plex.

**Why:** CA Appdata Backup skips `Plex-Media-Server` (it would stop Plex mid-stream), so the weekly offsite copy in `r2:homelab-backup/appdata-backup` has no Plex at all. Without the database, every library, watch history and play state is gone.

## What each run does
1. Checks that `Plex-Media-Server` is running and finds its database folder (works with the pms-docker, linuxserver and binhex layouts).
2. Copies `com.plexapp.plugins.library.db` and `com.plexapp.plugins.library.blobs.db` with Plex's own SQLite: `VACUUM INTO` reads one consistent snapshot while Plex keeps running.
3. Runs `PRAGMA quick_check` on each copy and stops if either is not `ok`.
4. Tars the copies with `Preferences.xml` into `/mnt/user/appdata/homelab-scripts/plex-db/plex_YYYYMMDD_HHMM.tar.gz` (folder 700, file 600, last 2 kept).
5. Uploads to `r2crypt:plex-db` and keeps the newest 14 there. It never prunes when the listing looks wrong.

Skipped: metadata, posters, cache, codecs and logs. Plex rebuilds them.

**It only uploads to a crypt remote.** `Preferences.xml` holds the server's Plex token, so if `r2crypt` is missing or isn't type `crypt`, the run uploads nothing, sends one Unraid warning and exits 2.

Failures send an Unraid alert. A good run is silent. The log is `/mnt/user/appdata/homelab-scripts/plex-db-r2.log`.

## One-time setup (Unraid terminal)
1. **Make the crypt remote.** It wraps the existing `r2` remote, so no new Cloudflare key is needed. This prints two passwords once. Save both in Vaultwarden **and** on paper: without them the backups can't be read.
   ```
   P1=$(openssl rand -base64 32); P2=$(openssl rand -base64 32)
   echo "SAVE THESE: password=$P1  password2=$P2"
   docker run --rm -v /mnt/user/appdata/rclone:/config/rclone rclone/rclone \
     --config /config/rclone/rclone.conf config create r2crypt crypt \
     remote=r2:homelab-backup/crypt filename_encryption=standard \
     directory_name_encryption=true password="$P1" password2="$P2" --obscure >/dev/null
   unset P1 P2
   ```
2. **Install the script** as a User Script:
   ```
   mkdir -p /boot/config/plugins/user.scripts/scripts/plex-db-r2
   cp backup/plex-db-r2.sh /boot/config/plugins/user.scripts/scripts/plex-db-r2/script
   ```
3. **Dry run** ("Run Script" with `--dry-run` as the argument, or `bash .../script --dry-run`). It makes and checks the local archive and uploads nothing. Read the log.
4. **Schedule** it: Settings → User Scripts → Custom, cron `30 5 * * *` (05:30, after Plex's 02:00–05:00 maintenance and the 02:00 Nextcloud dump).
5. After the first live run, check both views of the bucket:
   ```
   RC="docker run --rm -v /mnt/user/appdata/rclone:/config/rclone rclone/rclone --config /config/rclone/rclone.conf"
   $RC lsf r2crypt:plex-db          # readable names
   $RC lsf r2:homelab-backup/crypt  # scrambled names: proof it's encrypted
   ```

Settings are environment variables at the top of the script (`CONTAINER`, `REMOTE`, `KEEP_REMOTE`, `KEEP_LOCAL`, `STEP_TIMEOUT`).

## Restore
1. Download the newest archive:
   ```
   RC="docker run --rm -v /mnt/user/appdata/rclone:/config/rclone -v /mnt/user/appdata/homelab-scripts/plex-restore:/out rclone/rclone --config /config/rclone/rclone.conf"
   $RC lsf r2crypt:plex-db | sort | tail -3
   $RC copyto r2crypt:plex-db/plex_YYYYMMDD_HHMM.tar.gz /out/plex.tar.gz
   mkdir -p /tmp/plex-restore && tar -xzf /mnt/user/appdata/homelab-scripts/plex-restore/plex.tar.gz -C /tmp/plex-restore
   ```
2. `docker stop Plex-Media-Server`.
3. In the `Plug-in Support/Databases` folder, move the current `com.plexapp.plugins.library.db*` and `com.plexapp.plugins.library.blobs.db*` files (including any `-wal` and `-shm`) into a subfolder, then copy the two restored files in.
4. Match the owner of the files around them: `chown --reference=<a neighbouring file> <restored file>`.
5. Copy `Preferences.xml` back only for a rebuilt server. It carries the server's identity and token.
6. `docker start Plex-Media-Server`. Posters and metadata re-download over the next hours.

## Cost
R2 bills $0.015 per GB-month above the free 10 GB, and `appdata-backup` already uses ~9.5 GB. Fourteen nightly Plex copies add roughly 14 × the compressed database size (`du -sh` of the `Databases` folder is the upper bound per copy): a few cents to under a dollar a month.

## Tests
`bash backup/tests/test_plex_db_r2.sh` runs against stub `docker`/`rclone`/`notify` commands and a fake tree (CI runs it). Never run it on the Mac.

# Offload state offsite backup

`tiering-state-r2.sh` is a second nightly User Script. Every restore of an offloaded file depends on the tiering state folder (`TIERING_STATE_DIR`), and the Plex DB backup does not cover it.

**What it saves:** a consistent snapshot of `tiering.db` (`VACUUM INTO` run by the tiering container's Python while the runner keeps going, then `PRAGMA quick_check`), plus `nzb/`, `manifests/` (each `<id>.json` and `<id>.chunks`), `events/`, and `only-paths.txt` and `newznab_state.json` when they exist. It is uploaded to the same crypt remote and bucket as the Plex DB backup, under `r2crypt:tiering-state`, as `tiering-state_YYYYMMDD_HHMM.tar.gz`. Newest 14 kept remotely plus one copy per week for 8 older weeks (`KEEP_WEEKLY`), newest 2 locally in `/mnt/user/appdata/homelab-scripts/tiering-state`. Same rules as the Plex script: nothing leaves the box unless the remote is `crypt`, a bad remote listing never prunes, a sharp drop in offloaded rows or manifests (under half of the last good run) uploads but never prunes and raises an alert (clear it by deleting `counts.last` in the local folder once understood), `--dry-run` uploads nothing.

**Stubs:** it reads only the state folder by its host path. It never reads the tierfs mount, a stub or a library file (that would pull bytes from Usenet, or archive a stub as if it were media), and refuses a state folder on a FUSE mount. That includes Unraid's `/mnt/user` (shfs): set `TIERING_STATE_DIR` to its `/mnt/cache/...` or `/mnt/diskN/...` path. Stubs are rebuilt from the database, not backed up.

<<<<<<< HEAD
**Install:** `mkdir -p /boot/config/plugins/user.scripts/scripts/tiering-state-r2 && cp backup/tiering-state-r2.sh /boot/config/plugins/user.scripts/scripts/tiering-state-r2/script`, dry run first, then cron `30 6 * * *`: after the demote window (`TIERING_DEMOTE_WINDOW`, default 02:00-06:00) so the run does not overlap live demotes.

**Recovery point, in plain words:** a restore puts the tier back as it was when the archive was made, and no later. The archive runs once a night. Any file demoted after that run has its row, manifest and NZB only in the live state folder, so after a restore it has no row and no manifest, and its library link dangles (Plex and the arrs see a broken link). Everything demoted before the archive reads through the mount again, with the right bytes, and promotes whole. Nothing is lost for good if you keep the damaged state folder: move it aside, never delete it, until every dangling link is dealt with (see "Files demoted after the archive").

**Schedule:** run it once, after the demote window ends (`TIERING_DEMOTE_WINDOW`, default 02:00-06:00), so the archive holds the whole night's demotes and the run does not overlap live ones. Cron `30 6 * * *`. If you change the window, move the cron with it. The crypt remote is the one made for the Plex DB backup; no new setup.

## Restore
1. Stop the tier: `docker stop tiering`. The script refuses to restore while the container runs, while tierfs is still mounted, or while a runner still holds `tiering.db.lock` in the folder, and says which. Set `TIERFS_MOUNT` (the host path of the mount, the `fs` folder in the compose layout) in the script's settings so it checks the right mount; without it any tierfs mount on the host blocks a restore.
2. Move the damaged state folder's contents to a side folder and KEEP it. `DEST/tiering.db` must not exist.
3. `bash tiering-state-r2.sh --restore "$TIERING_STATE_DIR"` for the newest archive, or add an archive name as a third argument. It downloads, checks the gzip, unpacks without overwriting files already in DEST (`--skip-old-files`: a newer `nzb/` or `manifests/` file on disk stays) and removes any stale `-wal`, `-shm` and `-journal` beside the database, so the snapshot's rows are the only rows. A failed unpack deletes the download.
4. Match ownership (`chown -R --reference=<state folder> ...`).
5. Check the library: `bash tiering-state-r2.sh --verify-links "$TIERING_STATE_DIR" /mnt/disk1/Media /mnt/disk2/Media ...` (the folders the library links live in). It reads link targets only (never the files, so nothing is pulled from Usenet) and prints counts only: no titles, no paths. Exit 0: every link has a row. Exit 3: some links point at files demoted after the archive; their links and ids are in `dangling-links.txt` in the local archive folder (private, mode 600). It deletes and changes nothing.
6. `docker start tiering`.

## Files demoted after the archive
Take the ids from `dangling-links.txt` (second column) and either:
- **Bring them back from the kept old folder.** Copy each id's `manifests/<id>.json` and `manifests/<id>.chunks` and its NZB files (the `nzb_path` and `nzb_path2` of its old row) into the restored folder without overwriting anything (`cp -n`), then copy its row, with the container still stopped: `ATTACH 'OLD/tiering.db' AS old; INSERT OR IGNORE INTO files SELECT * FROM old.files WHERE id IN ('<id>', ...);` run in the tiering image's python (or any sqlite3) against the restored `tiering.db`. After `docker start tiering` the file reads through the mount and promotes like any other (the e2e drill does exactly this).
- **Or download them again.** Delete the dangling link (only after you decided this), and let Radarr/Sonarr search for the file again.

Tests: `bash backup/tests/test_tiering_state_r2.sh` (CI runs it) and the restore drill `tiering/e2e/test_tier_state_restore.py` (CI runs it in the tiering-e2e job, on the real tierfs mount): it backs up three offloaded files, loses the state folder, restores, and reads and promotes them through the mount. Never run them on the Mac.
=======
**Install:** `mkdir -p /boot/config/plugins/user.scripts/scripts/tiering-state-r2 && cp backup/tiering-state-r2.sh /boot/config/plugins/user.scripts/scripts/tiering-state-r2/script`, dry run first, then cron `30 6 * * *`. Assumption: the cron runs in Unraid's system time zone and `TIERING_DEMOTE_WINDOW` (default 02:00-06:00) in `TIERING_TZ`; keep the two equal, or move the cron, or the run can land inside the window. A demote still running at 06:00 can overrun it; the snapshot is consistent either way, and the next night picks up what it missed.

**Recovery point:** the archive is a night old. A file demoted after the snapshot has its manifest and NZB only in the live state folder, so keep the damaged folder (below). Files demoted in the window are covered by the 06:30 run the same morning. The crypt remote is the one made for the Plex DB backup; no new setup.

## Restore
1. `docker stop tiering` (the script refuses to restore while it runs).
2. Move the damaged state folder contents to a side folder and KEEP it. `DEST/tiering.db` must not exist. Files demoted after the archive have their manifests and NZBs only in that side folder, and the restored database does not know them: it has them as whole or missing, and promote only accepts offloaded, promoting, failed or offloading rows. Copying their `nzb/` and `manifests/` back does NOT make their symlinks work again: a player read past the stub head waits `TIERFS_WAIT_S` and fails, and the runner acts on stale rows. Reconcile those files by hand before the runner is on. Restore therefore creates `runner.paused` in DEST; delete it only once you have reconciled. Copy files back with `cp -n` so damaged copies never overwrite restored ones.
3. `bash tiering-state-r2.sh --restore "$TIERING_STATE_DIR"` for the newest archive, or add an archive name as a third argument. It downloads, checks the gzip, unpacks without overwriting files already in DEST (`--skip-old-files`), removes any stale `-wal`/`-shm`/`-journal` and creates `runner.paused`. A failed unpack deletes the download.
4. Match ownership (`chown -R --reference=<state folder> ...`), then `docker start tiering` (the runner stays paused until you delete `runner.paused`).

Test: `bash backup/tests/test_tiering_state_r2.sh` (CI runs it). Never run it on the Mac.
>>>>>>> origin/main
