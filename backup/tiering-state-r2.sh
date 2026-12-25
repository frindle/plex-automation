#!/bin/bash
# tiering-state-r2.sh -- nightly Unraid User Script: the offload tier's state -> encrypted R2.
#
# Why: every restore of an offloaded file depends on TIERING_STATE_DIR: tiering.db (the
# row for each file), nzb/ (the NZBs the bytes come back from), manifests/ (<id>.json and
# <id>.chunks, which tierfs checks every read against) and events/. Without them an
# offloaded file cannot be rebuilt from Usenet. plex-db-r2.sh covers only the Plex DB.
#
# What: a consistent SQLite snapshot of tiering.db (VACUUM INTO inside the tiering
# container, one read transaction, the runner keeps running; PRAGMA quick_check on the
# copy), tarred with nzb/, manifests/ and events/, then uploaded to the SAME rclone crypt
# remote as plex-db-r2.sh, under its own prefix (default r2crypt:tiering-state).
#
# Also archived when present: only_paths.txt or only-paths.txt (the allowlist TIERING_ONLY_PATHS points at)
# and newznab_state.json (the indexer budgets).
#
# Only the state folder is read, from its host path. Never the tierfs mount and never a
# stub or library file: reading those through tierfs would pull bytes from Usenet, and a
# stub archived as if it were the media would be a silent loss. tar stays on one
# filesystem and does not follow symlinks; the script refuses a state folder that is on a
# FUSE mount. That includes Unraid's /mnt/user (shfs): use the /mnt/cache or /mnt/diskN path.
#
# Retention: newest KEEP_REMOTE copies plus one per week for KEEP_WEEKLY older weeks. The
# offloaded-row and manifest counts are logged each run; when either falls below half of the
# last good run's, the run still uploads but never prunes and raises an alert (a state
# folder recreated empty must not push every good copy out). Clear it by deleting
# $LOCAL/counts.last once the drop is understood.
#
#   tiering-state-r2.sh [--dry-run]              snapshot, archive, upload, prune
#   tiering-state-r2.sh --restore DEST [NAME]    download (newest, or NAME), verify, unpack into DEST
#   tiering-state-r2.sh --verify-links STATE LIBDIR...   after a restore: count the library links into
#                                                TIERFS_MOUNT with no offloaded row or no manifest in
#                                                STATE (files demoted after the archive). Exit 75 if
#                                                another run holds the lock. Counts only in the log; the links go to
#                                                a private list file. Deletes and changes nothing.
#
# Every host path hangs off ROOT (default empty = the real host) so tests can run
# against a fake tree with stub docker/notify commands. See backup/README.md.

set -uo pipefail

ROOT="${ROOT:-}"
CONTAINER="${CONTAINER:-tiering}"
STATE_MOUNT="${STATE_MOUNT:-/state}"               # the state folder inside the container
DB_NAME="${DB_NAME:-tiering.db}"
DIRS="${DIRS:-nzb manifests events}"               # folders archived whole (must exist)
FILES="${FILES:-only_paths.txt only-paths.txt newznab_state.json}" # single files archived when present
LOCAL="${LOCAL:-$ROOT/mnt/user/appdata/homelab-scripts/tiering-state}"
RCLONE_CONFIG_DIR="${RCLONE_CONFIG_DIR:-$ROOT/mnt/user/appdata/rclone}"
RCLONE_IMAGE="${RCLONE_IMAGE:-rclone/rclone}"
REMOTE="${REMOTE:-r2crypt:tiering-state}"          # must be a crypt remote (checked)
KEEP_REMOTE="${KEEP_REMOTE:-14}"                   # newest nightly copies
KEEP_WEEKLY="${KEEP_WEEKLY:-8}"                    # plus the newest copy of each of this many older weeks
KEEP_LOCAL="${KEEP_LOCAL:-2}"
STEP_TIMEOUT="${STEP_TIMEOUT:-1800}"
LOG="${LOG:-$ROOT/mnt/user/appdata/homelab-scripts/tiering-state-r2.log}"
LOCK_FILE="${LOCK_FILE:-$ROOT/var/run/tiering-state-r2.lock}"
NOTIFY_CMD="${NOTIFY_CMD:-$ROOT/usr/local/emhttp/webGui/scripts/notify}"
DOCKER="${DOCKER:-docker}"
STAMP="${STAMP:-$(date +%Y%m%d_%H%M)}"
TIERFS_MOUNT="${TIERFS_MOUNT:-}"                   # where tierfs is mounted on the host; a restore refuses while it is
MOUNTINFO="${MOUNTINFO:-/proc/self/mountinfo}"
# normalised: no trailing slash; mountinfo writes a space in a path as \040
[ "${#TIERFS_MOUNT}" -gt 1 ] && TIERFS_MOUNT="${TIERFS_MOUNT%"${TIERFS_MOUNT##*[!/]}"}"
TIERFS_MOUNT_ENC="${TIERFS_MOUNT// /\\040}"
VL_NO_HOST_TOOLS="${VL_NO_HOST_TOOLS:-0}"          # 1: skip python3/sqlite3 on the host, read the database in a throwaway container
DANGLING_LIST="${DANGLING_LIST:-$LOCAL/dangling-links.txt}"
NAME_RE='^tiering-state_[0-9]{8}_[0-9]{4}\.tar\.gz$'

MODE=backup; DRY=0; RESTORE_DEST=""; RESTORE_NAME=""; VL_STATE=""
case "${1:-}" in
  --dry-run) DRY=1 ;;
  --restore) MODE=restore; RESTORE_DEST="${2:-}"; RESTORE_NAME="${3:-}"
             [ -n "$RESTORE_DEST" ] || { echo "usage: $0 --restore DEST [NAME]" >&2; exit 64; } ;;
  --verify-links) [ $# -ge 3 ] || { echo "usage: $0 --verify-links STATE LIBDIR..." >&2; exit 64; }
             MODE=verify; VL_STATE="$2"; shift 2 ;;
  "") ;;
  *) echo "usage: $0 [--dry-run | --restore DEST [NAME] | --verify-links STATE LIBDIR...]" >&2; exit 64 ;;
esac

STAGE=""
log()    { echo "$(date -u +%FT%TZ) $*"; }
notify() { [ -x "$NOTIFY_CMD" ] && "$NOTIFY_CMD" -e "Tiering state backup" -s "$1" -d "$2" -i "$3"; return 0; }
fail()   { log "FAIL: $1"; notify "Tiering state backup failed" "$1" alert; exit 1; }

rc() { # rclone in a throwaway container; LOCAL is mounted at /data (read-only unless RC_RW=1)
  local mode=ro; [ "${RC_RW:-0}" = 1 ] && mode=rw
  timeout "$STEP_TIMEOUT" "$DOCKER" run --rm \
    -v "$RCLONE_CONFIG_DIR:/config/rclone" -v "$LOCAL:/data:$mode" \
    "$RCLONE_IMAGE" --config /config/rclone/rclone.conf "$@"
}
snapshot() { # SRC DST (container paths): consistent copy of the live database
  timeout "$STEP_TIMEOUT" "$DOCKER" exec "$CONTAINER" python3 -c \
    'import sqlite3,sys
c=sqlite3.connect("file:"+sys.argv[1]+"?mode=ro",uri=True,timeout=30)
c.execute("VACUUM INTO ?",(sys.argv[2],)); c.close()' "$1" "$2"
}
quick_check() { # DB (container path)
  timeout "$STEP_TIMEOUT" "$DOCKER" exec "$CONTAINER" python3 -c \
    'import sqlite3,sys
c=sqlite3.connect("file:"+sys.argv[1]+"?mode=ro",uri=True)
print("\n".join(r[0] for r in c.execute("PRAGMA quick_check")))' "$1" 2>&1
}
count_offloaded() { # DB (container path)
  timeout "$STEP_TIMEOUT" "$DOCKER" exec "$CONTAINER" python3 -c \
    'import sqlite3,sys
c=sqlite3.connect("file:"+sys.argv[1]+"?mode=ro",uri=True)
print(c.execute("SELECT count(*) FROM files WHERE state=?",("offloaded",)).fetchone()[0])' "$1"
}
dropped() { # OFFLOADED MANIFESTS: true when either is under half of counts.last
  local po pm
  [ -r "$LOCAL/counts.last" ] || return 1   # first run: no baseline yet (and no error in the log)
  read -r po pm <"$LOCAL/counts.last" || return 1
  [ $(( $1 * 2 )) -lt "${po:-0}" ] || [ $(( $2 * 2 )) -lt "${pm:-0}" ]
}
prune_list() { # sorted listing on stdin-as-arg: names to delete = not newest KEEP_REMOTE, not weekly keepers
  local listing="$1" old o wk last="" keep=""
  old=$(head -n -"$KEEP_REMOTE" <<<"$listing")
  # newest first: the first copy seen of each week is that week's keeper, up to KEEP_WEEKLY weeks
  for o in $(sort -r <<<"$old"); do
    wk=$(date -d "$(echo "$o" | sed -E 's/^tiering-state_([0-9]{4})([0-9]{2})([0-9]{2}).*/\1-\2-\3/')" +%G%V 2>/dev/null) || continue
    [ "$wk" = "$last" ] && continue
    last="$wk"
    [ "$(wc -w <<<"$keep")" -lt "$KEEP_WEEKLY" ] && keep="$keep $o"
  done
  for o in $old; do grep -qw -- "$o" <<<"$keep" || echo "$o"; done
}
require_crypt() {
  local rname="${REMOTE%%:*}" rtype
  rtype=$(rc listremotes --long 2>/dev/null | awk -v n="$rname:" '$1==n {print $2}')
  [ "$rtype" = "crypt" ] && return 0
  log "remote $rname is ${rtype:-missing}, not crypt: nothing transferred (see backup/README.md)"
  notify "Tiering state backup not set up" "rclone remote $rname is ${rtype:-missing}; it must be a crypt remote" warning
  exit 2
}

backup() {
  log "=== start (dry=$DRY)"
  [ "$("$DOCKER" inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" = "true" ] \
    || fail "container $CONTAINER is not running"

  local src
  src=$("$DOCKER" inspect -f "{{range .Mounts}}{{if eq .Destination \"$STATE_MOUNT\"}}{{.Source}}{{end}}{{end}}" "$CONTAINER" 2>/dev/null)
  src="$ROOT$src"
  [ -n "$src" ] && [ -d "$src" ] || fail "no host folder for $STATE_MOUNT in $CONTAINER"
  [ -f "$src/$DB_NAME" ] || fail "$DB_NAME not found in the state folder"
  case "$(stat -f -c %T "$src" 2>/dev/null)" in
    *fuse*)
      case "$src" in
        "$ROOT"/mnt/user/*) fail "state folder is on /mnt/user (shfs, a FUSE mount): use its /mnt/cache or /mnt/diskN path" ;;
        *) fail "state folder is on a FUSE mount; refusing to read it (it could be tierfs, which pulls from Usenet)" ;;
      esac ;;
  esac
  local d
  for d in $DIRS; do [ -d "$src/$d" ] || fail "state folder has no $d/"; done

  [ "$DRY" -eq 1 ] || require_crypt

  STAGE="$src/.offsite-state-tmp"
  rm -rf "$STAGE"; mkdir -p "$STAGE" || fail "cannot create $STAGE"
  trap 'rm -rf "$STAGE"' EXIT
  local cstage="$STATE_MOUNT/.offsite-state-tmp" out
  snapshot "$STATE_MOUNT/$DB_NAME" "$cstage/$DB_NAME" || fail "snapshot of $DB_NAME failed"
  [ -s "$STAGE/$DB_NAME" ] || fail "snapshot of $DB_NAME is empty"
  out=$(quick_check "$cstage/$DB_NAME")
  [ "$out" = "ok" ] || fail "snapshot of $DB_NAME failed quick_check: $(echo "$out" | head -c 200)"
  log "snapshot $DB_NAME $(du -h "$STAGE/$DB_NAME" | cut -f1)"
  local n_off n_man
  n_off=$(count_offloaded "$cstage/$DB_NAME") || fail "cannot count offloaded rows in the snapshot"
  n_man=$(find "$src/manifests" -maxdepth 1 -name '*.json' | wc -l)
  log "offloaded rows: $n_off, manifests: $n_man"

  mkdir -p "$LOCAL" && chmod 700 "$LOCAL" || fail "cannot create $LOCAL"
  local f="tiering-state_${STAMP}.tar.gz" trc=0
  # Snapshot first, then the folders: a manifest or NZB newer than the snapshot is a harmless
  # extra file, but a row newer than its manifest would point at nothing.
  local extra="" x
  for x in $FILES; do [ -f "$src/$x" ] && extra="$extra $x"; done
  ( umask 077; tar --one-file-system -C "$STAGE" -czf "$LOCAL/$f.part" "$DB_NAME" \
      -C "$src" $DIRS $extra ) || trc=$?
  # tar exits 1 when a file changed while it was read (the runner is live): the archive
  # is still good, and the listing check below catches a truncated one.
  [ "$trc" -le 1 ] || { rm -f "$LOCAL/$f.part"; fail "tar failed (exit $trc)"; }
  [ "$trc" -eq 0 ] || log "warning: files changed while archiving"
  gzip -t "$LOCAL/$f.part" || { rm -f "$LOCAL/$f.part"; fail "archive check failed"; }
  # One listing pass, to a file: no pipe, so no SIGPIPE (a `grep -q` on the pipe exits at the
  # first member, tiering.db, and under pipefail the archive then looked broken once it
  # held a few hundred entries). It also gives the entry count.
  local lst="$LOCAL/$f.list" entries
  tar -tzf "$LOCAL/$f.part" >"$lst" 2>/dev/null \
    || { rm -f "$LOCAL/$f.part" "$lst"; fail "archive listing failed"; }
  sed 's|^\./||' "$lst" | grep -x "$DB_NAME" >/dev/null \
    || { rm -f "$LOCAL/$f.part" "$lst"; fail "archive has no $DB_NAME"; }
  entries=$(wc -l <"$lst"); rm -f "$lst"
  mv "$LOCAL/$f.part" "$LOCAL/$f"
  log "archived $f $(du -h "$LOCAL/$f" | cut -f1) ($entries entries)"

  ls -1 "$LOCAL"/tiering-state_*.tar.gz 2>/dev/null | sort | head -n -"$KEEP_LOCAL" | xargs -r rm -f

  if [ "$DRY" -eq 1 ]; then
    log "dry run: would upload $f to $REMOTE and keep $KEEP_REMOTE remote copies"
    log "=== done (dry)"; return 0
  fi

  rc copyto "/data/$f" "$REMOTE/$f" --s3-no-check-bucket --log-level INFO \
    || fail "$f not uploaded to $REMOTE"

  # Never prune on an empty listing or one that lacks the file just uploaded.
  local listing old o
  listing=$(rc lsf "$REMOTE" --files-only 2>/dev/null | grep -E "$NAME_RE" | sort)
  if ! grep -qx "$f" <<<"$listing"; then
    log "prune skipped: $f not in the remote listing"
  else
    if dropped "$n_off" "$n_man"; then
      log "prune skipped: counts dropped (offloaded $n_off, manifests $n_man; last good $(cat "$LOCAL/counts.last"))"
      notify "Tiering state backup: counts dropped" \
        "offloaded rows $n_off / manifests $n_man fell below half of the last good run; nothing pruned. Check the state folder, then delete counts.last" alert
    else
      echo "$n_off $n_man" >"$LOCAL/counts.last"
      old=$(prune_list "$listing")
      for o in $old; do log "prune $o"; rc deletefile "$REMOTE/$o" || log "prune of $o failed"; done
    fi
  fi
  log "=== ok"
}

tierfs_mounted() { # true when a tierfs mount is live (at TIERFS_MOUNT when that is set)
  MP="$TIERFS_MOUNT_ENC" awk 'BEGIN { mp = ENVIRON["MP"] } { for (i = 7; i < NF && $i != "-"; i++);
    if ($i == "-" && $(i + 2) == "tierfs" && (mp == "" || $5 == mp)) f = 1 } END { exit !f }' "$MOUNTINFO" 2>/dev/null
}
runner_holds_lock() { # the runner flocks <db>.lock for as long as it runs
  local l="$RESTORE_DEST/$DB_NAME.lock"
  [ -e "$l" ] || return 1
  if ( exec 8<"$l" && flock -n 8 ); then return 1; fi
  return 0
}

restore() {
  # Prints to the terminal (and the log). Never overwrites a live state folder.
  log "=== restore into $RESTORE_DEST"
  [ "$("$DOCKER" inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" = "true" ] \
    && { log "container $CONTAINER is running: stop it first (docker stop $CONTAINER)"; exit 1; }
  tierfs_mounted \
    && { log "tierfs is still mounted${TIERFS_MOUNT:+ at TIERFS_MOUNT}: stop tierfs (and the runner) first. Nothing was restored"; exit 1; }
  runner_holds_lock \
    && { log "the runner still holds $RESTORE_DEST/$DB_NAME.lock: stop it first. Nothing was restored"; exit 1; }
  [ -e "$RESTORE_DEST/$DB_NAME" ] && { log "$RESTORE_DEST/$DB_NAME exists: move it away (and keep it) first"; exit 1; }
  require_crypt
  local name="$RESTORE_NAME" listing
  if [ -z "$name" ]; then
    listing=$(rc lsf "$REMOTE" --files-only 2>/dev/null | grep -E "$NAME_RE" | sort)
    name=$(tail -n 1 <<<"$listing")
    [ -n "$name" ] || { log "no archive in $REMOTE"; exit 1; }
  fi
  grep -qE "$NAME_RE" <<<"$name" || { log "bad archive name: $name"; exit 64; }
  mkdir -p "$LOCAL" "$RESTORE_DEST" && chmod 700 "$LOCAL" || { log "cannot create folders"; exit 1; }
  RC_RW=1 rc copyto "$REMOTE/$name" "/data/restore-$name" --s3-no-check-bucket || { log "download of $name failed"; exit 1; }
  local a="$LOCAL/restore-$name"
  gzip -t "$a" || { log "downloaded archive is corrupt"; rm -f "$a"; exit 1; }
  # --skip-old-files: never overwrite an nzb/ or manifest already in DEST
  tar -xzf "$a" --skip-old-files -C "$RESTORE_DEST" || { log "unpack failed"; rm -f "$a"; exit 1; }
  # a leftover -wal, -shm or -journal belongs to the database that was lost, not to this one
  rm -f "$a" "$RESTORE_DEST/$DB_NAME-wal" "$RESTORE_DEST/$DB_NAME-shm" "$RESTORE_DEST/$DB_NAME-journal"
  # The restored rows are a night old: pause the runner until the state is reconciled.
  : >"$RESTORE_DEST/runner.paused"
  [ -s "$RESTORE_DEST/$DB_NAME" ] || { log "restored $DB_NAME missing"; exit 1; }
  log "restored $name into $RESTORE_DEST with runner.paused set. Check ownership (chown --reference), run --verify-links, copy back newer nzb/ and manifests/ with cp -n and reconcile, then start $CONTAINER."
  log "=== ok"
}

DB_ROWS_PY='import sqlite3,sys
c=sqlite3.connect("file:"+sys.argv[1]+"?mode=ro",uri=True)
print("\n".join(r[0]+"\t"+str(r[1]) for r in c.execute("SELECT id, state FROM files")))'
db_ids() { # DB (host path): every row as "id<TAB>state", one per line
  if [ "$VL_NO_HOST_TOOLS" != 1 ] && command -v python3 >/dev/null 2>&1; then
    python3 -c "$DB_ROWS_PY" "$1"
  elif [ "$VL_NO_HOST_TOOLS" != 1 ] && command -v sqlite3 >/dev/null 2>&1; then
    sqlite3 -readonly -separator "$(printf '\t')" "$1" 'SELECT id, state FROM files'
  else
    # the container is stopped during a restore: borrow its image for a throwaway read-only run
    local img dir; img=$("$DOCKER" inspect -f '{{.Config.Image}}' "$CONTAINER" 2>/dev/null)
    [ -n "$img" ] || return 1
    dir=$(dirname "$1")
    timeout "$STEP_TIMEOUT" "$DOCKER" run --rm --entrypoint python3 -v "$dir:/state:ro" "$img" \
      -c "$DB_ROWS_PY" "/state/$(basename "$1")"
  fi
}

verify_links() { # LIBDIR...: library links into the tierfs mount whose id the restored database lacks
  log "=== verify-links"
  [ -f "$VL_STATE/$DB_NAME" ] || { log "no $DB_NAME in the state folder"; exit 1; }
  local ids d l t b id st total=0 missing=0 nrows
  ids=$(db_ids "$VL_STATE/$DB_NAME") || { log "cannot read $DB_NAME (no python3 or sqlite3 on the host, and no tiering image for a throwaway container)"; exit 1; }
  declare -A known=()
  # a link is good only when its row can serve it (offloaded, offloading, promoting or failed) and
  # its manifest exists: a 'whole' row (register.py makes one per arr file) or a row with no manifest dangles
  while IFS=$'\t' read -r id st; do
    [ -n "$id" ] || continue
    nrows=$((${nrows:-0} + 1))
    case "$st" in
      offloaded|offloading|promoting|failed) [ -f "$VL_STATE/manifests/$id.json" ] && known[$id]=1 ;;
    esac
  done <<<"$ids"
  nrows=${nrows:-0}
  mkdir -p "$(dirname "$DANGLING_LIST")" && chmod 700 "$(dirname "$DANGLING_LIST")" || { log "cannot create the list folder"; exit 1; }
  ( umask 077; : >"$DANGLING_LIST" ) || { log "cannot write the list file"; exit 1; }
  for d in "$@"; do
    [ -d "$d" ] || { log "library folder not found (skipped)"; continue; }
    # readlink only: the link target is never opened, so tierfs is never asked for bytes
    while IFS= read -r -d '' l; do
      t=$(readlink "$l"); b=${t##*/}; id=${b%%.*}
      [ -z "$TIERFS_MOUNT" ] || [[ $t == "$TIERFS_MOUNT"/* ]] || continue   # only links into tierfs
      [[ $id =~ ^[0-9a-f]{16}$ ]] || continue
      total=$((total + 1))
      [ -n "${known[$id]:-}" ] && continue
      missing=$((missing + 1)); printf '%s\t%s\n' "$l" "$id" >>"$DANGLING_LIST"
    done < <(find "$d" -type l -print0)
  done
  log "library links into tierfs: $total; rows in the restored database: $nrows; dangling links (no usable row or no manifest): $missing"
  if [ "$missing" -eq 0 ]; then rm -f "$DANGLING_LIST"; log "=== ok"; return 0; fi
  log "these $missing links point at files demoted after the archive: they have no offloaded row or no manifest, so they dangle. Nothing was deleted or changed"
  log "every one of them is listed in dangling-links.txt in the local archive folder (private, mode 600): link, then id"
  log "to get a file back: copy its nzb/ and manifests/ files and its row from the kept old state folder (backup/README.md), or delete the link and let Radarr/Sonarr download it again"
  log "=== done, $missing dangling"
  return 3
}

mkdir -p "$(dirname "$LOG")" "$(dirname "$LOCK_FILE")"
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "already running" >&2
  # a restore or a check that did not run must not look like an all-clear
  [ "$MODE" = backup ] && exit 0
  exit 75
fi
if [ "$MODE" = restore ]; then restore 2>&1 | tee -a "$LOG"; exit "${PIPESTATUS[0]}"; fi
if [ "$MODE" = verify ]; then verify_links "$@" 2>&1 | tee -a "$LOG"; exit "${PIPESTATUS[0]}"; fi
backup >>"$LOG" 2>&1
