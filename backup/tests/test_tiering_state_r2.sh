#!/bin/bash
# Tests for backup/tiering-state-r2.sh with stub docker/rclone/notify and a fake tree.
# The SQLite snapshot and quick_check run for real (python3 stands in for the container's).
# Run: bash backup/tests/test_tiering_state_r2.sh   (in claude-sandbox or CI, never on the Mac)

SCRIPT="$(cd "$(dirname "$0")/.." && pwd)/tiering-state-r2.sh"
PASS=0; FAIL=0; CUR=""
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT

ok()  { PASS=$((PASS + 1)); }
bad() { FAIL=$((FAIL + 1)); echo "  FAIL [$CUR] $*"; }
eq()  { [ "$2" = "$3" ] && ok || bad "$1: got '$2' want '$3'"; }
has() { grep -q -- "$2" "$3" 2>/dev/null && ok || bad "$1: '$2' not in $(basename "$3")"; }

setup() { # name
  CUR="$1"; echo "- $1"
  R="$WORK/$1"; rm -rf "$R"; mkdir -p "$R/bin" "$R/remote" "$R/usr/local/emhttp/webGui/scripts" "$R/var/run"
  ST="$R/appdata/tiering"; mkdir -p "$ST/nzb" "$ST/manifests" "$ST/events"
  python3 - "$ST/tiering.db" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1]); c.execute("PRAGMA journal_mode=WAL")
c.execute("CREATE TABLE files (id TEXT PRIMARY KEY, state TEXT)")
c.executemany("INSERT INTO files VALUES (?,?)", [("a1", "offloaded"), ("b2", "whole")])
c.commit()
# leave the connection open with an uncheckpointed WAL: a plain file copy would miss rows
c.execute("INSERT INTO files VALUES ('c3','offloaded')"); c.commit()

PY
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
      *Mounts*)  echo "/appdata/tiering" ;;
    esac ;;
  exec)
    # exec tiering python3 -c CODE ARG...
    code="$5"; shift 5
    args=(); for a in "$@"; do args+=("$(map "$a")"); done
    case "$code" in
      *VACUUM*) [ "${FAIL_SNAP:-0}" = 1 ] && exit 1; python3 -c "$code" "${args[@]}" ;;
      *quick_check*) if [ -n "${QC:-}" ]; then echo "$QC"; else python3 -c "$code" "${args[@]}"; fi ;;
      *) exit 9 ;;
    esac ;;
  run)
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
  unset RUNNING FAIL_SNAP QC CRYPT_TYPE FAIL_UPLOAD EMPTY_LIST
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
eq "snapshot has WAL rows" "$(python3 -c "import sqlite3;print(sqlite3.connect('$WORK/x/tiering.db').execute('select count(*) from files').fetchone()[0])")" 3
eq "snapshot integrity" "$(python3 -c "import sqlite3;print(sqlite3.connect('$WORK/x/tiering.db').execute('pragma quick_check').fetchone()[0])")" ok
eq "nzb intact" "$(cat "$WORK/x/nzb/a1.nzb")" "nzb-one"
eq "local archive kept" "$(ls "$(LOCAL_DIR)")" "$A"
eq "local folder private" "$(stat -c %a "$(LOCAL_DIR)")" "700"
eq "archive private" "$(stat -c %a "$(LOCAL_DIR)/$A")" "600"
eq "no notification" "$(cat "$R/notify.log")" ""
eq "live db untouched" "$(python3 -c "import sqlite3;print(sqlite3.connect('$ST/tiering.db').execute('select count(*) from files').fetchone()[0])")" 3
has "logged ok" "=== ok" "$(LOGF)"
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
rmdir "$ST/nzb"; run; eq "exit" "$RC" 1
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
eq "local keeps 2" "$(ls "$(LOCAL_DIR)" | tr '\n' ' ')" "tiering-state_20261112_0615.tar.gz tiering-state_20261113_0615.tar.gz "

# --- restore: back up, wipe the state folder, restore the newest, compare
setup restore_roundtrip
run; eq "backup exit" "$RC" 0
STAMP=20261114_0615 run
mkdir -p "$WORK/rt_dest"; rm -rf "$WORK/rt_dest"; REST="$R/restored"
export RUNNING=false
run --restore "$REST"; eq "restore exit" "$RC" 0
eq "restored members" "$(cd "$REST" && find . -type f | sed 's|^\./||' | sort | tr '\n' ' ')" \
  "events/events.jsonl manifests/a1.chunks manifests/a1.json nzb/a1.nzb tiering.db "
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

echo "passed $PASS, failed $FAIL"
[ "$FAIL" -eq 0 ]
