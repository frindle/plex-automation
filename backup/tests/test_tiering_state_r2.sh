#!/bin/bash
# Tests for backup/tiering-state-r2.sh with stub docker/rclone/notify and a fake tree.
# The SQLite snapshot and quick_check run for real (python3 stands in for the container's).
# Run: bash backup/tests/test_tiering_state_r2.sh   (in claude-sandbox or CI, never on the Mac)

SCRIPT="$(cd "$(dirname "$0")/.." && pwd)/tiering-state-r2.sh"
PASS=0; FAIL=0; CUR=""
WORK="$(mktemp -d)"; WPID=""
stop_writer() { [ -n "$WPID" ] && { kill -9 "$WPID"; wait "$WPID"; } 2>/dev/null; WPID=""; }
trap 'stop_writer; rm -rf "$WORK"' EXIT
REALTAR="$(command -v tar)"

ok()  { PASS=$((PASS + 1)); }
bad() { FAIL=$((FAIL + 1)); echo "  FAIL [$CUR] $*"; }
eq()  { [ "$2" = "$3" ] && ok || bad "$1: got '$2' want '$3'"; }
has() { grep -q -- "$2" "$3" 2>/dev/null && ok || bad "$1: '$2' not in $(basename "$3")"; }

setup() { # name
  CUR="$1"; echo "- $1"
  R="$WORK/$1"; rm -rf "$R"; mkdir -p "$R/bin" "$R/remote" "$R/usr/local/emhttp/webGui/scripts" "$R/var/run"
  ST="$R/appdata/tiering"; mkdir -p "$ST/nzb" "$ST/manifests" "$ST/events"
  stop_writer
  # A live writer, as the runner is: WAL with autocheckpoint off so committed rows stay only in
  # the -wal, plus an open write transaction with a row that is never committed. It stays alive
  # for the whole run (killed with -9, so nothing checkpoints); a plain file copy of tiering.db
  # misses the committed rows, and a snapshot must hold them but not the open row.
  python3 - "$ST/tiering.db" "$R/writer.ready" <<'PY' &
import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1], isolation_level=None)
c.execute("PRAGMA journal_mode=WAL"); c.execute("PRAGMA wal_autocheckpoint=0")
c.execute("CREATE TABLE files (id TEXT PRIMARY KEY, state TEXT)")
c.executemany("INSERT INTO files VALUES (?,?)", [("a1", "offloaded"), ("b2", "whole")])
c.execute("INSERT INTO files VALUES ('c3','offloaded')")
c.execute("BEGIN IMMEDIATE"); c.execute("INSERT INTO files VALUES ('u4','offloaded')")
open(sys.argv[2], "w").close()
time.sleep(600)
PY
  WPID=$!
  for _ in $(seq 100); do [ -e "$R/writer.ready" ] && break; sleep 0.1; done
  echo "nzb-one" >"$ST/nzb/a1.nzb"; echo '{"id":"a1"}' >"$ST/manifests/a1.json"; echo "chunks" >"$ST/manifests/a1.chunks"
  echo '{}' >"$ST/events/events.jsonl"
  mkdir -p "$ST/.stubs-not-state"; : >"$ST/runner.paused"
  : >"$R/notify.log"; : >"$R/docker.log"
  printf '#!/bin/sh\necho "$@" >>"%s/notify.log"\n' "$R" >"$R/usr/local/emhttp/webGui/scripts/notify"
  chmod +x "$R/usr/local/emhttp/webGui/scripts/notify"
  cat >"$R/bin/docker" <<'EOF2'
#!/bin/bash
echo "$*" >>"$R/docker.log"
map() { echo "$R/appdata/tiering${1#/state}"; }
case "$1" in
  inspect)
    case "$3" in
      *Running*) echo "${RUNNING:-true}" ;;
      *Mounts*)  echo "${MNT:-/appdata/tiering}" ;;
      *Image*)   echo "${IMG-tiering-image}" ;;
    esac ;;
  exec)
    # exec tiering python3 -c CODE ARG...
    code="$5"; shift 5
    args=(); for a in "$@"; do args+=("$(map "$a")"); done
    case "$code" in
      *VACUUM*) [ "${FAIL_SNAP:-0}" = 1 ] && exit 1; python3 -c "$code" "${args[@]}" ;;
      *quick_check*) if [ -n "${QC:-}" ]; then echo "$QC"; else python3 -c "$code" "${args[@]}"; fi ;;
      *"SELECT count"*) [ -n "${COUNT_FAIL:-}" ] && exit 1; python3 -c "$code" "${args[@]}" ;;
      *) exit 9 ;;
    esac ;;
  run)
    case "$*" in *--entrypoint*)  # a throwaway read of the database in the tiering image
      v=""; code=""; arg=""
      for ((i = 1; i <= $#; i++)); do
        a="${!i}"; j=$((i + 1)); k=$((i + 2))
        [ "$a" = -v ] && v="${!j%%:/state:ro}"
        [ "$a" = -c ] && { code="${!j}"; arg="${!k}"; }
      done
      echo "image-read $*" >>"$R/docker.log"
      python3 -c "$code" "$v${arg#/state}"; exit $? ;;
    esac
    shift; L=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -v) case "$2" in *:/data:*) L="${2%%:/data:*}" ;; esac; shift 2 ;;
        --rm) shift ;;
        rclone/rclone) shift; break ;;
        *) shift ;;
      esac
    done
    [ "$1" = "--config" ] && shift 2
    case "$1" in
      listremotes) echo "r2:      s3"; [ -n "${CRYPT_TYPE-crypt}" ] && echo "r2crypt: ${CRYPT_TYPE-crypt}" ;;
      copyto)
        case "$2" in
          /data/*) [ "${FAIL_UPLOAD:-0}" = 1 ] && exit 1; cp "$L/${2#/data/}" "$R/remote/${3#*:tiering-state/}" ;;
          *)       cp "$R/remote/${2#*:tiering-state/}" "$L/${3#/data/}" ;;
        esac ;;
      lsf) [ "${EMPTY_LIST:-0}" = 1 ] || ls -1 "$R/remote" ;;
      deletefile) rm -f "$R/remote/${2#*:tiering-state/}" ;;
    esac ;;
esac
EOF2
  chmod +x "$R/bin/docker"
  unset MOUNTINFO TIERFS_MOUNT VL_NO_HOST_TOOLS IMG RUNNING FAIL_SNAP QC CRYPT_TYPE FAIL_UPLOAD EMPTY_LIST MNT KEEP_WEEKLY
  : >"$R/mountinfo.none"; export MOUNTINFO="$R/mountinfo.none"  # the host's own mounts (a busy runner has tierfs) must not count
}

run() { # args...
  ( export R; PATH="$R/bin:$PATH" ROOT="$R" DOCKER="$R/bin/docker" STAMP="${STAMP:-20261113_0615}" \
      bash "$SCRIPT" "$@" ); RC=$?
}
LOCAL_DIR() { echo "$R/mnt/user/appdata/homelab-scripts/tiering-state"; }
LOGF() { echo "$R/mnt/user/appdata/homelab-scripts/tiering-state-r2.log"; }
A=tiering-state_20261113_0615.tar.gz
stage_gone() { [ ! -e "$ST/.offsite-state-tmp" ] && ok || bad "stage folder left behind"; }
members() { tar -tzf "$1" | sed 's|^\./||' | grep -v '/$' | sort | tr '\n' ' '; }

setup happy
run; eq "exit" "$RC" 0
eq "remote files" "$(ls "$R/remote")" "$A"
eq "archive contents" "$(members "$R/remote/$A")" \
  "events/events.jsonl manifests/a1.chunks manifests/a1.json nzb/a1.nzb tiering.db "
eq "no stubs-not-state or pause file" "$(tar -tzf "$R/remote/$A" | grep -c 'stubs\|paused\|offsite')" 0
mkdir "$WORK/x"; tar -xzf "$R/remote/$A" -C "$WORK/x"
[ -s "$ST/tiering.db-wal" ] && ok || bad "fixture left no -wal: the snapshot test proves nothing"
eq "snapshot has the committed WAL rows only" "$(python3 -c "import sqlite3;print(','.join(r[0] for r in sqlite3.connect('$WORK/x/tiering.db').execute('select id from files order by id')))")" "a1,b2,c3"
eq "plain cp would miss them" "$(cp "$ST/tiering.db" "$WORK/plain.db"; python3 -c "
import sqlite3
try: print(sqlite3.connect('$WORK/plain.db').execute('select count(*) from files').fetchone()[0])
except Exception as e: print('missing')")" missing
eq "snapshot has WAL rows" "$(python3 -c "import sqlite3;print(sqlite3.connect('$WORK/x/tiering.db').execute('select count(*) from files').fetchone()[0])")" 3
eq "snapshot integrity" "$(python3 -c "import sqlite3;print(sqlite3.connect('$WORK/x/tiering.db').execute('pragma quick_check').fetchone()[0])")" ok
eq "nzb intact" "$(cat "$WORK/x/nzb/a1.nzb")" "nzb-one"
eq "local archive kept" "$(ls "$(LOCAL_DIR)" | grep -v counts.last)" "$A"
eq "local folder private" "$(stat -c %a "$(LOCAL_DIR)")" "700"
eq "archive private" "$(stat -c %a "$(LOCAL_DIR)/$A")" "600"
eq "no notification" "$(cat "$R/notify.log")" ""
eq "live db untouched" "$(python3 -c "import sqlite3;print(sqlite3.connect('$ST/tiering.db').execute('select count(*) from files').fetchone()[0])")" 3
has "logged ok" "=== ok" "$(LOGF)"
if grep -q "No such file" "$(LOGF)"; then bad "first run logs a shell error for the missing counts.last"; else ok; fi
has "counts logged" "offloaded rows: 2, manifests: 1" "$(LOGF)"
eq "counts remembered" "$(cat "$(LOCAL_DIR)/counts.last")" "2 1"
stage_gone

setup no_crypt_remote
export CRYPT_TYPE=""; run; eq "exit" "$RC" 2
eq "nothing uploaded" "$(ls "$R/remote")" ""
has "warned" "not set up" "$R/notify.log"
eq "no local archive" "$(ls "$(LOCAL_DIR)" 2>/dev/null)" ""

setup remote_not_crypt
export CRYPT_TYPE="s3"; run; eq "exit" "$RC" 2
eq "nothing uploaded" "$(ls "$R/remote")" ""

setup tiering_stopped
export RUNNING=false; run; eq "exit" "$RC" 1
has "alert" "not running" "$R/notify.log"
eq "nothing uploaded" "$(ls "$R/remote")" ""

setup missing_nzb_dir
rm -r "$ST/nzb"; run; eq "exit" "$RC" 1
has "alert" "no nzb/" "$R/notify.log"
eq "nothing uploaded" "$(ls "$R/remote")" ""

setup quick_check_fails
export QC="*** in database main *** Page 7 is never used"; run; eq "exit" "$RC" 1
has "alert" "quick_check" "$R/notify.log"
eq "nothing uploaded" "$(ls "$R/remote")" ""
eq "no local archive" "$(ls "$(LOCAL_DIR)" 2>/dev/null)" ""
stage_gone

setup snapshot_fails
export FAIL_SNAP=1; run; eq "exit" "$RC" 1
has "alert" "snapshot of tiering.db failed" "$R/notify.log"
stage_gone

setup upload_fails
export FAIL_UPLOAD=1; run; eq "exit" "$RC" 1
has "alert" "not uploaded" "$R/notify.log"
eq "local archive still kept" "$(ls "$(LOCAL_DIR)")" "$A"

setup dry_run
export CRYPT_TYPE=""; run --dry-run; eq "exit" "$RC" 0
eq "nothing uploaded" "$(ls "$R/remote")" ""
eq "local archive made" "$(ls "$(LOCAL_DIR)")" "$A"
if grep -q listremotes "$R/docker.log"; then bad "dry run asked rclone"; else ok; fi
stage_gone

setup bad_arg
run --apply; eq "exit" "$RC" 64
run --restore; eq "restore needs dest" "$RC" 64

setup prune_remote
export KEEP_WEEKLY=0
for d in 01 02 03 04 05 06 07 08 09 10 11 12 13 14 15; do : >"$R/remote/tiering-state_202611${d}_0615.tar.gz"; done
: >"$R/remote/notes.txt"
STAMP=20261116_0615 run; eq "exit" "$RC" 0
eq "remote count" "$(ls "$R/remote" | grep -c '^tiering-state_')" 14
eq "oldest gone" "$(ls "$R/remote" | grep '^tiering-state_' | head -1)" "tiering-state_20261103_0615.tar.gz"
eq "newest kept" "$(ls "$R/remote" | grep '^tiering-state_' | tail -1)" "tiering-state_20261116_0615.tar.gz"
eq "other files untouched" "$(ls "$R/remote" | grep -c notes.txt)" 1

setup prune_skipped_on_bad_listing
for d in 01 02 03 04 05 06 07 08 09 10 11 12 13 14 15; do : >"$R/remote/tiering-state_202611${d}_0615.tar.gz"; done
export EMPTY_LIST=1; STAMP=20261116_0615 run; eq "exit" "$RC" 0
eq "nothing pruned" "$(ls "$R/remote" | grep -c '^tiering-state_')" 16
has "logged skip" "prune skipped" "$(LOGF)"

setup prune_local
mkdir -p "$(LOCAL_DIR)"; for d in 10 11 12; do : >"$(LOCAL_DIR)/tiering-state_202611${d}_0615.tar.gz"; done
run; eq "exit" "$RC" 0
eq "local keeps 2" "$(ls "$(LOCAL_DIR)" | grep -v counts.last | tr '\n' ' ')" "tiering-state_20261112_0615.tar.gz tiering-state_20261113_0615.tar.gz "

# --- restore: back up, wipe the state folder, restore the newest, compare
setup restore_roundtrip
run; eq "backup exit" "$RC" 0
STAMP=20261114_0615 run
mkdir -p "$WORK/rt_dest"; rm -rf "$WORK/rt_dest"; REST="$R/restored"
export RUNNING=false
run --restore "$REST"; eq "restore exit" "$RC" 0
eq "restored members" "$(cd "$REST" && find . -type f | sed 's|^\./||' | sort | tr '\n' ' ')" \
  "events/events.jsonl manifests/a1.chunks manifests/a1.json nzb/a1.nzb runner.paused tiering.db "
eq "restored rows" "$(python3 -c "import sqlite3;print(sqlite3.connect('$REST/tiering.db').execute('select group_concat(id) from files order by id').fetchone()[0])")" "a1,b2,c3"
eq "restored nzb" "$(cat "$REST/nzb/a1.nzb")" "nzb-one"
eq "restore download removed" "$(ls "$(LOCAL_DIR)" | grep -c '^restore-')" 0
has "restore logged" "restored tiering-state_20261114_0615" "$(LOGF)"

setup restore_named
run; STAMP=20261114_0615 run
export RUNNING=false
run --restore "$R/r1" tiering-state_20261113_0615.tar.gz; eq "exit" "$RC" 0
has "named archive used" "restored tiering-state_20261113_0615" "$(LOGF)"

setup restore_refuses_live_container
run --restore "$R/r2"; eq "exit" "$RC" 1
eq "nothing extracted" "$(ls "$R/r2" 2>/dev/null)" ""

setup restore_refuses_existing_db
run; export RUNNING=false
mkdir -p "$R/r3"; echo keep >"$R/r3/tiering.db"
run --restore "$R/r3"; eq "exit" "$RC" 1
eq "db untouched" "$(cat "$R/r3/tiering.db")" "keep"

setup restore_empty_remote
export RUNNING=false; run --restore "$R/r4"; eq "exit" "$RC" 1
has "says none" "no archive" "$(LOGF)"

setup restore_bad_name
export RUNNING=false; run --restore "$R/r5" "../../etc/passwd"; eq "exit" "$RC" 64

# --- weekly keepers, and the guard against a state folder that came back empty
setup prune_weekly
for d in 03 04 05 06 07 08 09 10 11 12 13 14 15; do : >"$R/remote/tiering-state_202611${d}_0615.tar.gz"; done
for d in 20261027 20261028 20261020 20261013 20261006; do : >"$R/remote/tiering-state_${d}_0615.tar.gz"; done
export KEEP_WEEKLY=2; STAMP=20261116_0615 run; eq "exit" "$RC" 0
eq "weekly keepers stay" "$(ls "$R/remote" | grep -c 'tiering-state_2026102[08]')" 2
eq "other old copies pruned" "$(ls "$R/remote" | grep -c 'tiering-state_2026102[7]\|tiering-state_2026100\|tiering-state_2026101')" 0
eq "recent 14 kept" "$(ls "$R/remote" | grep -c 'tiering-state_202611')" 14

setup prune_refused_on_count_drop
mkdir -p "$(LOCAL_DIR)"; echo "20 10" >"$(LOCAL_DIR)/counts.last"
for d in 01 02 03 04 05 06 07 08 09 10 11 12 13 14 15; do : >"$R/remote/tiering-state_202611${d}_0615.tar.gz"; done
export KEEP_WEEKLY=0; STAMP=20261116_0615 run; eq "exit" "$RC" 0
eq "new copy still uploaded" "$(ls "$R/remote" | grep -c 20261116)" 1
eq "nothing pruned" "$(ls "$R/remote" | grep -c '^tiering-state_')" 16
has "alert" "counts dropped" "$R/notify.log"
has "logged" "prune skipped: counts dropped" "$(LOGF)"
eq "baseline kept" "$(cat "$(LOCAL_DIR)/counts.last")" "20 10"

setup single_files_archived
echo "/media/tv" >"$ST/only-paths.txt"; echo "/media/tv" >"$ST/only_paths.txt"; echo '{"budget":1}' >"$ST/newznab_state.json"
run; eq "exit" "$RC" 0
eq "members" "$(members "$R/remote/$A")" \
  "events/events.jsonl manifests/a1.chunks manifests/a1.json newznab_state.json nzb/a1.nzb only-paths.txt only_paths.txt tiering.db "

# --- safety behaviours
setup refuses_fuse
printf '#!/bin/sh\n[ "$1" = "-f" ] && { echo fuseblk; exit 0; }\nexec stat "$@"\n' >"$R/bin/stat"; chmod +x "$R/bin/stat"
run; eq "exit" "$RC" 1
has "alert" "FUSE" "$R/notify.log"
eq "nothing uploaded" "$(ls "$R/remote")" ""
eq "no local archive" "$(ls "$(LOCAL_DIR)" 2>/dev/null)" ""

setup refuses_shfs_with_a_clear_message
printf '#!/bin/sh\n[ "$1" = "-f" ] && { echo fuseblk; exit 0; }\nexec stat "$@"\n' >"$R/bin/stat"; chmod +x "$R/bin/stat"
mkdir -p "$R/mnt/user/appdata"; ln -s "$ST" "$R/mnt/user/appdata/tiering"; export MNT=/mnt/user/appdata/tiering
run; eq "exit" "$RC" 1
has "says shfs and the way out" "/mnt/cache" "$R/notify.log"
if grep -q tierfs "$R/notify.log"; then bad "misleading tierfs message"; else ok; fi

mktar() { # TAR_RC / TAR_X_RC force the exit status of create / extract runs
  printf '#!/bin/bash\necho "$*" >>"%s/tar.log"\n"%s" "$@"; rc=$?\ncase "$*" in\n *-czf*) [ -n "${TAR_RC:-}" ] && exit $TAR_RC ;;\n *-xzf*) [ -n "${TAR_X_RC:-}" ] && exit $TAR_X_RC ;;\nesac\nexit $rc\n' "$R" "$REALTAR" >"$R/bin/tar"
  chmod +x "$R/bin/tar"
}
setup tar_exit_1_is_accepted
mktar; export TAR_RC=1; run; eq "exit" "$RC" 0
eq "uploaded" "$(ls "$R/remote")" "$A"
has "warning logged" "files changed while archiving" "$(LOGF)"

setup tar_exit_2_fails
mktar; export TAR_RC=2; run; eq "exit" "$RC" 1
has "alert" "tar failed" "$R/notify.log"
eq "nothing uploaded" "$(ls "$R/remote")" ""
eq "no partial archive" "$(ls "$(LOCAL_DIR)" 2>/dev/null)" ""
unset TAR_RC

setup restore_removes_stale_wal
run; export RUNNING=false
mkdir -p "$R/rw"; echo junk >"$R/rw/tiering.db-wal"; echo junk >"$R/rw/tiering.db-shm"
run --restore "$R/rw"; eq "exit" "$RC" 0
[ ! -e "$R/rw/tiering.db-wal" ] && [ ! -e "$R/rw/tiering.db-shm" ] && ok || bad "stale -wal/-shm left beside the restored database"
eq "rows" "$(python3 -c "import sqlite3;print(','.join(r[0] for r in sqlite3.connect('$R/rw/tiering.db').execute('select id from files order by id')))")" "a1,b2,c3"

setup restore_keeps_existing_files
run; export RUNNING=false
mkdir -p "$R/rk/nzb"; echo "newer" >"$R/rk/nzb/a1.nzb"
run --restore "$R/rk"; eq "exit" "$RC" 0
eq "existing nzb kept" "$(cat "$R/rk/nzb/a1.nzb")" "newer"
eq "manifest restored" "$(cat "$R/rk/manifests/a1.json")" '{"id":"a1"}'

setup restore_unpack_failure_removes_download
run; export RUNNING=false
mktar; export TAR_X_RC=2
run --restore "$R/ru"; eq "exit" "$RC" 1
has "logged" "unpack failed" "$(LOGF)"
eq "download removed" "$(ls "$(LOCAL_DIR)" | grep -c '^restore-')" 0
unset TAR_X_RC

# --- restore drill: refusals while the stack runs, a leftover journal, and --verify-links
mountinfo() { # MOUNTPOINT SOURCE: a one-line mountinfo file
  printf '41 30 0:38 / %s rw,relatime shared:5 - fuse.tierfs %s rw,user_id=0\n' "$1" "$2" >"$R/mountinfo"
}
setup restore_refuses_mounted_tierfs
run; export RUNNING=false
mountinfo /srv/tier/fs tierfs
export MOUNTINFO="$R/mountinfo" TIERFS_MOUNT=/srv/tier/fs
run --restore "$R/m1"; eq "exit" "$RC" 1
has "clear message" "tierfs is still mounted" "$(LOGF)"
eq "nothing extracted" "$(ls "$R/m1" 2>/dev/null)" ""
eq "nothing downloaded" "$(ls "$(LOCAL_DIR)" | grep -c '^restore-')" 0
export TIERFS_MOUNT=/srv/other/fs
run --restore "$R/m2"; eq "a tierfs at another mount point does not block" "$RC" 0
unset TIERFS_MOUNT
run --restore "$R/m3"; eq "no mount point given: any tierfs mount blocks" "$RC" 1
mountinfo /srv/tier/fs ext4
run --restore "$R/m4"; eq "a mount that is not tierfs does not block" "$RC" 0

setup restore_refuses_mounted_tierfs_odd_mount_points
run; export RUNNING=false
mountinfo '/srv/tier/fs' tierfs; export MOUNTINFO="$R/mountinfo" TIERFS_MOUNT=/srv/tier/fs/
run --restore "$R/o1"; eq "a trailing slash in TIERFS_MOUNT still matches" "$RC" 1
mountinfo '/srv/my\040tier/fs' tierfs; export TIERFS_MOUNT='/srv/my tier/fs'
run --restore "$R/o2"; eq "a path with a space matches mountinfo's 040 form" "$RC" 1
has "clear message" "tierfs is still mounted" "$(LOGF)"

setup restore_refuses_running_runner
run; export RUNNING=false
mkdir -p "$R/r6"; : >"$R/r6/tiering.db.lock"
( exec 7>"$R/r6/tiering.db.lock"; flock 7; exec sleep 60 ) & HOLD=$!
sleep 0.5
run --restore "$R/r6"; eq "exit" "$RC" 1
has "clear message" "runner still holds" "$(LOGF)"
eq "nothing extracted" "$(ls "$R/r6" | grep -vc '^tiering.db.lock$')" 0
kill "$HOLD"; wait "$HOLD" 2>/dev/null
run --restore "$R/r6"; eq "an unheld lock file does not block" "$RC" 0

setup restore_removes_stale_journal
run; export RUNNING=false
mkdir -p "$R/rj"; echo junk >"$R/rj/tiering.db-journal"
run --restore "$R/rj"; eq "exit" "$RC" 0
[ ! -e "$R/rj/tiering.db-journal" ] && ok || bad "stale -journal left beside the restored database"
eq "integrity" "$(python3 -c "import sqlite3;print(sqlite3.connect('$R/rj/tiering.db').execute('pragma quick_check').fetchone()[0])")" ok

mklinks() { # DBFILE: rows a(offloaded+manifest) b(offloaded+manifest) d(whole+manifest) e(offloaded, NO manifest);
  # LIB holds links to a, b, c (no row), d, e into the mount, plus two links that point elsewhere and a plain file
  python3 - "$1" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1]); c.execute("CREATE TABLE files (id TEXT PRIMARY KEY, state TEXT)")
c.executemany("INSERT INTO files VALUES (?,?)", [("aaaaaaaaaaaaaaaa", "offloaded"), ("bbbbbbbbbbbbbbbb", "offloaded"),
    ("dddddddddddddddd", "whole"), ("1111111111111111", "offloaded")])
c.commit()
PY
  mkdir -p "$(dirname "$1")/manifests"
  for m in aaaaaaaaaaaaaaaa bbbbbbbbbbbbbbbb dddddddddddddddd; do echo '{}' >"$(dirname "$1")/manifests/$m.json"; done
  LIB="$R/lib/Secret Title (2001)"; mkdir -p "$LIB"
  ln -s /mnt/tier/fs/aaaaaaaaaaaaaaaa.mkv "$LIB/known1.mkv"
  ln -s /mnt/tier/fs/bbbbbbbbbbbbbbbb.mkv "$LIB/known2.mkv"
  ln -s /mnt/tier/fs/cccccccccccccccc.mkv "$LIB/lost.mkv"
  ln -s /mnt/tier/fs/dddddddddddddddd.mkv "$LIB/whole-row.mkv"
  ln -s /mnt/tier/fs/1111111111111111.mkv "$LIB/no-manifest.mkv"
  ln -s /elsewhere/movie.mkv "$LIB/other.mkv"; echo data >"$LIB/plain.mkv"
  ln -s /elsewhere/eeeeeeeeeeeeeeee.mkv "$LIB/not-tierfs.mkv"
}
setup verify_links_counts_and_lists
mkdir -p "$R/vs"; mklinks "$R/vs/tiering.db"
export TIERFS_MOUNT=/mnt/tier/fs/   # a trailing slash must not matter
run --verify-links "$R/vs" "$R/lib"; eq "exit 3 when links dangle" "$RC" 3
has "counts: a whole row and a row without a manifest dangle too; a link outside tierfs is not counted" "library links into tierfs: 5; rows in the restored database: 4; dangling links (no usable row or no manifest): 3" "$(LOGF)"
has "says how to get it back" "kept old state folder" "$(LOGF)"
has "says the arr route" "Radarr/Sonarr" "$(LOGF)"
has "says nothing deleted" "Nothing was deleted" "$(LOGF)"
if grep -q 'Secret\|lost.mkv\|cccccccc\|/mnt/tier' "$(LOGF)"; then bad "log names a title, path or id"; else ok; fi
L="$(LOCAL_DIR)/dangling-links.txt"
eq "list names the dangling links" "$(cut -f2 "$L" | sort | tr '\n' ' ')" "1111111111111111 cccccccccccccccc dddddddddddddddd "
has "list names the lost link" "lost.mkv" "$L"
eq "list private" "$(stat -c %a "$L")" 600
eq "links untouched" "$(readlink "$R/lib/Secret Title (2001)/lost.mkv")" "/mnt/tier/fs/cccccccccccccccc.mkv"
eq "nothing deleted" "$(find "$R/lib" | wc -l)" 10
setup verify_links_all_known
export TIERFS_MOUNT=/mnt/tier/fs
mkdir -p "$R/vs"; mklinks "$R/vs/tiering.db"; rm "$R/lib/Secret Title (2001)/"{lost,whole-row,no-manifest}.mkv
run --verify-links "$R/vs" "$R/lib"; eq "exit 0 when all good" "$RC" 0
has "counts" "dangling links (no usable row or no manifest): 0" "$(LOGF)"
[ ! -e "$(LOCAL_DIR)/dangling-links.txt" ] && ok || bad "stale list kept"
setup verify_links_no_mount_set_counts_every_id_link
mkdir -p "$R/vs"; mklinks "$R/vs/tiering.db"
run --verify-links "$R/vs" "$R/lib"; eq "exit" "$RC" 3
has "without TIERFS_MOUNT every id-named link counts" "library links into tierfs: 6; rows in the restored database: 4; dangling links (no usable row or no manifest): 4" "$(LOGF)"
setup verify_links_without_host_tools_reads_in_the_tiering_image
mkdir -p "$R/vs"; mklinks "$R/vs/tiering.db"; export TIERFS_MOUNT=/mnt/tier/fs VL_NO_HOST_TOOLS=1
run --verify-links "$R/vs" "$R/lib"; eq "exit" "$RC" 3
has "same counts" "library links into tierfs: 5; rows in the restored database: 4; dangling links (no usable row or no manifest): 3" "$(LOGF)"
has "read through a throwaway container" "image-read run --rm --entrypoint python3 -v $R/vs:/state:ro tiering-image" "$R/docker.log"
export IMG=""; run --verify-links "$R/vs" "$R/lib"; eq "no host tools and no image: refuses" "$RC" 1
has "says why" "no python3 or sqlite3 on the host" "$(LOGF)"
setup verify_and_restore_exit_75_when_the_lock_is_busy
mkdir -p "$R/vs"; mklinks "$R/vs/tiering.db"; run; export RUNNING=false
( exec 7>"$R/var/run/tiering-state-r2.lock"; flock 7; exec sleep 60 ) & HOLD=$!
sleep 0.5
run --verify-links "$R/vs" "$R/lib"; eq "verify: no false all-clear" "$RC" 75
run --restore "$R/lk"; eq "restore" "$RC" 75
eq "nothing restored" "$(ls "$R/lk" 2>/dev/null)" ""
run; eq "the nightly backup still exits 0 when it is already running" "$RC" 0
kill "$HOLD"; wait "$HOLD" 2>/dev/null
setup verify_links_usage
run --verify-links "$R/vs"; eq "needs a library folder" "$RC" 64
setup verify_links_no_db
mkdir -p "$R/vs"; run --verify-links "$R/vs" "$R"; eq "no db" "$RC" 1
# A real state folder holds thousands of manifests. tiering.db is the first archive member, so a
# `grep -q` on the listing pipe exits early and, under pipefail, killed every run with SIGPIPE.
setup many_manifests
for i in $(seq 1500); do echo "{\"id\":\"m$i\"}" >"$ST/manifests/m$i.json"; echo c >"$ST/manifests/m$i.chunks"; done
run; eq "exit" "$RC" 0
eq "uploaded" "$(ls "$R/remote")" "$A"
has "entry count" "(30[0-9][0-9] entries)" "$(LOGF)"
eq "nothing left over" "$(ls "$(LOCAL_DIR)" | grep -c '\.list$\|\.part$')" 0

# tar must never cross into another mount (a real mount needs root, so the flag is checked).
setup tar_stays_on_one_filesystem
mktar; run; eq "exit" "$RC" 0
has "create uses --one-file-system" "one-file-system.*-czf" "$R/tar.log"

setup restore_pauses_runner
run; export RUNNING=false
run --restore "$R/rp"; eq "exit" "$RC" 0
[ -e "$R/rp/runner.paused" ] && ok || bad "restore did not create runner.paused"
has "tells how to copy back" "cp -n" "$(LOGF)"


echo "passed $PASS, failed $FAIL"
[ "$FAIL" -eq 0 ]
