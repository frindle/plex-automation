#!/bin/bash
# Tests for tiering/glacier-mover.sh against a fake /mnt tree (cache, disk1..3).
# Run: bash tiering/tests/test_glacier.sh    (run it in claude-sandbox, never on the Mac)
# Nothing here touches real shares: every path lives under a mktemp ROOT.

SCRIPT="$(cd "$(dirname "$0")/.." && pwd)/glacier-mover.sh"
PASS=0; FAIL=0; CUR=""
WORK="$(mktemp -d)"; trap 'kill $(jobs -p) 2>/dev/null; rm -rf "$WORK"' EXIT
NOW=$(date +%s); DAY=86400

ok()   { PASS=$((PASS + 1)); }
bad()  { FAIL=$((FAIL + 1)); echo "  FAIL [$CUR] $*"; }
check() { # desc cmd...
  local d="$1"; shift
  if "$@" >/dev/null 2>&1; then ok; else bad "$d"; fi
}
eq() { [ "$2" = "$3" ] && ok || bad "$1: got '$2' want '$3'"; }

setup() { # name
  CUR="$1"; echo "- $1"
  R="$WORK/$1"; rm -rf "$R"; mkdir -p "$R/mnt"/{cache,disk1,disk2,disk3} "$R/bin"
  M="$R/mnt"; CAP=10000; export R M
  cat >"$R/ovr.sh" <<'EOF'
fs_stats() { echo "$CAP $(find "$M/$1" -type f -printf '%s\n' | awk '{s+=$1}END{print s+0}')"; }
gate_call() { cat >/dev/null; : >"$R/gate.flag.$1"; }          # default: gate answers nothing -> overridden per test
EOF
  # default gate: every path is free
  cat >>"$R/ovr.sh" <<'EOF'
gate_call() { echo gate >>"$R/gate.calls"; while IFS= read -r p; do echo "$p" >>"$R/gate.paths"; printf 'free\tno torrent\t%s\n' "$p"; done; }
pause_call() { local n=0 p; while IFS= read -r p; do [ -n "$p" ] || continue; echo "$p" >>"$R/pause.paths"; n=$((n+1)); printf 'paused\th%s\n' "$(basename "$p")"; done; echo pause >>"$R/pause.calls"; }
resume_call() { while IFS= read -r h; do echo "$h" >>"$R/resume.hashes"; done; echo resume >>"$R/resume.calls"; }
active_roots_call() { cat "$R/active.tsv" 2>/dev/null; return 0; }    # default: no torrent is active
EOF
  : >"$R/notify.log"
  printf '#!/bin/sh\necho "$@" >>"%s/notify.log"\n' "$R" >"$R/bin/notify"; chmod +x "$R/bin/notify"
}

# mkf DISK REL BYTES ATIME_DAYS_AGO [MODE]  -> file, mtime 2 days old, atime N days ago
mkf() {
  local f="$M/$1/$2"; mkdir -p "$(dirname "$f")"
  head -c "$3" /dev/urandom >"$f"; chmod "${5:-644}" "$f"
  touch -m -d "@$((NOW - 2 * DAY))" "$f"; touch -a -d "@$((NOW - $4 * DAY))" "$f"
}

run() { # [extra extras] ; env: EXTRA_OVR (code), flags in $FLAGS
  env SCRIPT="$SCRIPT" ROOT="$R" CAP="$CAP" R="$R" M="$M" LOG_FILE="$R/glacier.log" LOG_DIR="$R" LOCK_FILE="$R/lock" \
      NOTIFY_CMD="$R/bin/notify" TIERING_API=http://127.0.0.1:9 MIN_AGE_DAYS="${MIN_AGE_DAYS:-0}" PAUSE_SETTLE_SEC=0 MOVE_WINDOW= FILL_START_PCT=0 TURBO_MIN_BYTES=0 ${ENVX:-} \
      bash -c 'source "$SCRIPT"; source "$R/ovr.sh"; eval "$EXTRA_OVR"; main "$@"' harness "$@" 2>&1
}
EXTRA_OVR=""; export EXTRA_OVR

onglacier() { [ -f "$M/disk1/$1" ]; }
gone()      { [ ! -e "$M/disk1/$1" ]; }
src()       { [ -f "$M/$1/$2" ]; }

# ---------------------------------------------------------------------------
setup atime_ranking_and_fill
for i in 01 02 03 04 05 06 07 08 09 10 11 12; do          # 01 = oldest atime, 12 = newest
  mkf disk$((10#$i % 2 + 2)) "data/Media/f$i.mkv" 1000 $((200 - 10#$i))
done
out="$(run --apply)"; rc=$?
eq "exit code" "$rc" 0
for i in 01 02 03 04 05 06 07 08 09; do check "oldest f$i moved" onglacier "data/Media/f$i.mkv"; done
for i in 10 11 12; do check "newest f$i stays" gone "data/Media/f$i.mkv"; done
used=$(find "$M/disk1" -type f -printf '%s\n' | awk '{s+=$1}END{print s}')
check "disk1 stops at or below 98% (9800)" test "$used" -le 9800
echo "$out" | grep -q 'moved=9 ' && ok || bad "summary says moved=9: $out"
src disk2 data/Media/f10.mkv && ok || bad "f10 on disk2 remains"

setup fill_stop_uses_existing_usage
mkf disk1 data/Media/existing.mkv 8000 1000
mkf disk2 data/Media/a.mkv 1000 100
mkf disk2 data/Media/b.mkv 1000 90
mkf disk3 data/Media/c.mkv 500 80
run --apply >/dev/null
check "a fits (oldest)" onglacier data/Media/a.mkv
check "b does not fit the 98% line" gone data/Media/b.mkv
check "smaller c fits the remaining room" onglacier data/Media/c.mkv
used=$(find "$M/disk1" -type f -printf '%s\n' | awk '{s+=$1}END{print s}')
eq "disk1 used 9500" "$used" 9500

setup already_full
mkf disk1 data/Media/existing.mkv 9900 1000
mkf disk2 data/Media/a.mkv 100 100
out="$(run --apply)"
check "nothing moved when glacier is past 98%" gone data/Media/a.mkv
echo "$out" | grep -q 'nothing to do' && ok || bad "says nothing to do"

setup nightly_cap
for i in 1 2 3 4 5; do mkf disk2 "data/Media/f$i.mkv" 1000 $((100 - i)); done
ENVX="NIGHTLY_CAP_BYTES=3000" run --apply >/dev/null
n=$(find "$M/disk1" -type f | wc -l); eq "cap 3000 bytes -> 3 files" "$n" 3
check "oldest three went" onglacier data/Media/f1.mkv
check "fourth stayed" gone data/Media/f4.mkv

setup hardlink_groups
mkf disk2 data/Media/h/a.mkv 1000 100
ln "$M/disk2/data/Media/h/a.mkv" "$M/disk2/data/Media/h/b.mkv"
# group with a member in Downloads: must stay whole
mkf disk2 data/Media/g/x.mkv 1000 90
mkdir -p "$M/disk2/data/Downloads/Complete"; ln "$M/disk2/data/Media/g/x.mkv" "$M/disk2/data/Downloads/Complete/x.mkv"
# group with a member in another share
mkf disk2 data/Media/k/y.mkv 1000 80
mkdir -p "$M/disk2/other"; ln "$M/disk2/data/Media/k/y.mkv" "$M/disk2/other/y.mkv"
run --apply >/dev/null
check "group a/b moved" onglacier data/Media/h/a.mkv
check "group a/b moved (b)" onglacier data/Media/h/b.mkv
ia=$(stat -c %i "$M/disk1/data/Media/h/a.mkv"); ib=$(stat -c %i "$M/disk1/data/Media/h/b.mkv")
eq "still hardlinked on glacier" "$ia" "$ib"
check "a/b removed from disk2" test ! -e "$M/disk2/data/Media/h/a.mkv" -a ! -e "$M/disk2/data/Media/h/b.mkv"
check "downloads-linked group untouched" src disk2 data/Media/g/x.mkv
check "downloads link untouched" src disk2 data/Downloads/Complete/x.mkv
check "other-share-linked group untouched" src disk2 data/Media/k/y.mkv
check "no half group on glacier" gone data/Media/g/x.mkv

setup open_file_skipped
mkf disk2 data/Media/open.mkv 1000 100
mkf disk2 data/Media/closed.mkv 1000 90
sleep 60 <"$M/disk2/data/Media/open.mkv" & holder=$!
sleep 0.3
out="$(run --apply)"
kill $holder 2>/dev/null
check "open file stays" src disk2 data/Media/open.mkv
check "open file not on glacier" gone data/Media/open.mkv
check "closed file moved" onglacier data/Media/closed.mkv
echo "$out" | grep -q 'file is open' && ok || bad "logs the open-file skip"

setup verify_failure_keeps_source
mkf disk2 data/Media/a.mkv 1000 100
mkf disk2 data/Media/b.mkv 1000 90
EXTRA_OVR='files_match() { return 1; }'
out="$(run --apply)"; rc=$?
unset EXTRA_OVR; EXTRA_OVR=""; export EXTRA_OVR
eq "exit code 1 on failure" "$rc" 1
check "source a intact" src disk2 data/Media/a.mkv
check "source b intact" src disk2 data/Media/b.mkv
check "no bad copy left on glacier (a)" gone data/Media/a.mkv
check "no bad copy left on glacier (b)" gone data/Media/b.mkv
echo "$out" | grep -q 'failed=2' && ok || bad "summary says failed=2: $out"
grep -q 'warning' "$R/notify.log" && ok || bad "notify uses warning importance on failures"

setup rsync_failure_keeps_source
mkf disk2 data/Media/a.mkv 1000 100
EXTRA_OVR='rsync() { return 23; }'
run --apply >/dev/null; rc=$?
EXTRA_OVR=""; export EXTRA_OVR
eq "exit code 1" "$rc" 1
check "source intact" src disk2 data/Media/a.mkv

setup size_mismatch_keeps_source
mkf disk2 data/Media/a.mkv 1000 100
EXTRA_OVR='rsync() { command rsync "$@"; local d="${@: -1}"; truncate -s 10 "$d/data/Media/a.mkv"; }'
run --apply >/dev/null; rc=$?
EXTRA_OVR=""; export EXTRA_OVR
eq "exit code 1" "$rc" 1
check "source intact after short copy" src disk2 data/Media/a.mkv
check "short copy removed" gone data/Media/a.mkv

setup skip_list
NEVER="Downloads Incomplete InfluxDB Docker Documents Sandbox ollama-models appdata system domains Vault bloom-ledger GC timemachine-mac resell-tracker .hidden"
for d in $NEVER; do
  mkf disk2 "data/$d/x.mkv" 1000 300
  mkf disk2 "data/Media/deep/$d/y.mkv" 1000 300
done
mkf disk2 appdata/plex/z.mkv 1000 300
mkf disk2 data/Media/ok.mkv 1000 100
run --apply >/dev/null
check "ordinary file moved" onglacier data/Media/ok.mkv
for d in $NEVER; do
  check "$d top-level not moved" src disk2 "data/$d/x.mkv"
  check "$d under media root not moved" src disk2 "data/Media/deep/$d/y.mkv"
done
check "other share not moved" src disk2 appdata/plex/z.mkv
n=$(find "$M/disk1" -type f | wc -l); eq "only one file on glacier" "$n" 1

setup allowlist_extensions_and_roots
mkf disk2 data/Media/Movies/Film/film.mkv 1000 100
mkf disk2 data/Media/Music/Album/t.flac 500 100
mkf disk2 data/Media/Books/b.m4b 500 100
mkf disk2 data/Media/Movies/Film/notes.txt 100 100
mkf disk2 data/Media/Movies/Film/cover.jpg 100 100
mkf disk2 data/Media/Movies/Film/run.sh 100 100
mkf disk2 data/Other/loose.mkv 1000 100                   # media ext but outside the roots
mkf disk3 Plex/lib/p.mkv 1000 100                         # Plex share is not a default root
out="$(run --apply)"
check "video moved" onglacier data/Media/Movies/Film/film.mkv
check "audio moved" onglacier data/Media/Music/Album/t.flac
check "audiobook moved" onglacier data/Media/Books/b.m4b
for f in notes.txt cover.jpg run.sh; do check "$f (not media) stays" src disk2 data/Media/Movies/Film/$f; done
check "media outside roots stays" src disk2 data/Other/loose.mkv
check "Plex share stays" src disk3 Plex/lib/p.mkv
echo "$out" | grep -q 'rejected files by rule' && ok || bad "prints reject counts"
echo "$out" | grep -Eq '3 +not a media file' && ok || bad "counts 3 non-media rejects: $out"

setup custom_roots_list
mkf disk2 data/Media/a.mkv 1000 100
mkf disk3 Plex/lib/p.mkv 1000 100
ENVX="MEDIA_ROOTS=Plex/lib" run --apply >/dev/null
check "Plex root now allowed" onglacier Plex/lib/p.mkv
check "data/Media no longer a root" src disk2 data/Media/a.mkv

setup sidecars_move_with_main
mkf disk2 data/Media/Show/ep1.mkv 1000 100
mkf disk2 data/Media/Show/ep1.en.srt 50 100
mkf disk2 data/Media/Show/ep1.nfo 20 100
mkf disk2 data/Media/Show/ep2.mkv 1000 90
mkf disk2 data/Media/Show/orphan.srt 10 100
mkf disk2 data/Media/Show/tvshow.nfo 10 100
out="$(run --apply)"
for f in ep1.mkv ep1.en.srt ep1.nfo ep2.mkv; do check "$f moved" onglacier data/Media/Show/$f; done
check "orphan sidecar stays" src disk2 data/Media/Show/orphan.srt
check "show-level nfo stays" src disk2 data/Media/Show/tvshow.nfo
echo "$out" | grep -Eq '2 +sidecar without a main file' && ok || bad "counts orphan sidecars"

setup sidecars_follow_main_when_main_blocked
mkf disk2 data/Media/Show/ep1.mkv 1000 100
mkf disk2 data/Media/Show/ep1.en.srt 50 100
touch -m -d "@$((NOW - 2 * DAY))" "$M/disk2/data/Media/Show/ep1.mkv"
sleep 60 <"$M/disk2/data/Media/Show/ep1.mkv" & holder=$!
sleep 0.3
run --apply >/dev/null
kill $holder 2>/dev/null
check "open main stays" src disk2 data/Media/Show/ep1.mkv
check "its sidecar stays too" src disk2 data/Media/Show/ep1.en.srt

setup never_move_classes
mkf disk2 data/Media/lib/Backup.sparsebundle/band.mkv 1000 300
mkf disk2 data/Media/lib/a.db 1000 300
mkf disk2 data/Media/lib/a.sqlite 1000 300
mkf disk2 data/Media/lib/a.sqlite3 1000 300
mkf disk2 data/Media/lib/a.tsm 1000 300
mkf disk2 data/Media/lib/a.wal 1000 300
mkf disk2 data/Media/lib/a.db-wal 1000 300
mkf disk2 data/Media/lib/vm.img 1000 300
mkf disk2 data/Media/lib/vm.qcow2 1000 300
mkf disk2 data/Media/lib/vm.vdisk 1000 300
mkf disk2 data/Media/lib/.hiddenfile.mkv 1000 300
mkf disk2 data/Media/lib/.cache/h.mkv 1000 300
mkf disk2 data/Media/lib/ok.mkv 1000 300
out="$(run --apply)"
check "plain media moved" onglacier data/Media/lib/ok.mkv
n=$(find "$M/disk1" -type f | wc -l); eq "only the plain file moved" "$n" 1
echo "$out" | grep -Eq '1 +sparsebundle' && ok || bad "counts sparsebundle"
echo "$out" | grep -Eq '[0-9]+ +database or VM disk file' && ok || bad "counts db/vm"
echo "$out" | grep -Eq '2 +hidden folder or file' && ok || bad "counts hidden"

setup recent_mtime_30_days
mkf disk2 data/Media/old.mkv 1000 100
mkf disk2 data/Media/month.mkv 1000 100
mkf disk2 data/Media/new.mkv 1000 100
touch -m -d "@$((NOW - 40 * DAY))" "$M/disk2/data/Media/old.mkv"
touch -m -d "@$((NOW - 29 * DAY))" "$M/disk2/data/Media/month.mkv"
touch -m -d "@$((NOW - 60))" "$M/disk2/data/Media/new.mkv"
out="$(MIN_AGE_DAYS=30 run --apply)"
check "40 day old file moved" onglacier data/Media/old.mkv
check "29 day old file stays" src disk2 data/Media/month.mkv
check "a minute old file stays" src disk2 data/Media/new.mkv
echo "$out" | grep -Eq '2 +modified within 30 days' && ok || bad "counts recent mtime: $out"
grep -q 'MIN_AGE_DAYS:-30' "$SCRIPT" && ok || bad "default is 30 days"

setup open_recheck_before_copy
mkf disk2 data/Media/a.mkv 1000 100
EXTRA_OVR='is_open() { local n; n=$(cat "$R/open.n" 2>/dev/null || echo 0); n=$((n+1)); echo $n >"$R/open.n"; [ "$n" -ge 2 ]; }'
out="$(run --apply)"; EXTRA_OVR=""; export EXTRA_OVR
check "opened after planning: stays" src disk2 data/Media/a.mkv
check "never copied" gone data/Media/a.mkv
echo "$out" | grep -q 're-checked before copy' && ok || bad "logs the pre-copy recheck"

setup open_recheck_before_delete
mkf disk2 data/Media/a.mkv 1000 100
EXTRA_OVR='is_open() { local n; n=$(cat "$R/open.n" 2>/dev/null || echo 0); n=$((n+1)); echo $n >"$R/open.n"; [ "$n" -ge 3 ]; }'
out="$(run --apply)"; EXTRA_OVR=""; export EXTRA_OVR
check "opened during copy: source kept" src disk2 data/Media/a.mkv
check "copy removed" gone data/Media/a.mkv
echo "$out" | grep -q 're-checked before delete' && ok || bad "logs the pre-delete recheck"

setup dry_run_vs_apply
mkf disk2 data/Media/Show/S01/a.mkv 3000 100
mkf disk3 data/Media/Movie/b.mkv 2000 90
out="$(run)"; rc=$?                                 # no flag = dry run
eq "dry exit" "$rc" 0
check "dry run moved nothing (a)" src disk2 data/Media/Show/S01/a.mkv
check "dry run moved nothing (b)" src disk3 data/Media/Movie/b.mkv
n=$(find "$M/disk1" -type f | wc -l); eq "glacier empty after dry run" "$n" 0
echo "$out" | grep -q 'WOULD MOVE' && ok || bad "prints move list"
echo "$out" | grep -q 'per-disk  disk2 -> disk1: 1 file(s)' && ok || bad "per-disk count disk2: $out"
echo "$out" | grep -q 'per-disk  disk3 -> disk1: 1 file(s)' && ok || bad "per-disk count disk3"
echo "$out" | grep -q 'top folders by bytes' && ok || bad "top folders heading"
echo "$out" | grep -q 'data/Media/Show' && ok || bad "top folders lists a folder"
check "dry run sent no notification" test ! -s "$R/notify.log"
grep -q gate "$R/gate.calls" && ok || bad "dry run still classifies through the gate"
check "dry run makes no pause call" test ! -e "$R/pause.calls"
check "dry run makes no resume call" test ! -e "$R/resume.calls"
out="$(run --apply)"
check "apply moved a" onglacier data/Media/Show/S01/a.mkv
check "apply moved b" onglacier data/Media/Movie/b.mkv
check "apply gone from source" test ! -e "$M/disk2/data/Media/Show/S01/a.mkv"
eq "one notification" "$(wc -l <"$R/notify.log")" 1
grep -q 'moved 2, failed 0, skipped 0' "$R/notify.log" && ok || bad "notify subject counts: $(cat "$R/notify.log")"
check "free files are never paused" test ! -e "$R/pause.calls"

setup dry_run_sums_match_total
mkf disk2 data/Media/Movie/c.mkv 3000 100
mkf disk2 data/Media/Movie/c.en.srt 10 100
mkf disk2 data/Media/Movie/c.nfo 5 100
out="$(run)"
echo "$out" | grep -q 'per-disk  disk2 -> disk1: 3 file(s), 3.02 KB' && ok || bad "per-disk bytes count the unit once: $(echo "$out" | grep per-disk)"
echo "$out" | grep -q 'totals: moved=3 (3.02 KB)' && ok || bad "totals match per-disk: $(echo "$out" | grep totals)"
echo "$out" | grep -qE '^.*3\.02 KB  3 file\(s\)  data/Media/Movie' && ok || bad "top folder bytes count the unit once: $(echo "$out" | grep -A3 'top folders')"

setup top_20_folders
for i in $(seq 1 25); do mkf disk2 "data/Media/Show$i/S01/e.mkv" $((100 + i)) 100; done
out="$(run)"
nlines=$(echo "$out" | sed -n '/top folders by bytes/,/totals:/p' | grep -c 'file(s)')
eq "top folders capped at 20" "$nlines" 20

setup metadata_preserved
mkf disk2 data/Media/m.mkv 1000 100 640
mt=$(stat -c %Y "$M/disk2/data/Media/m.mkv"); at=$(stat -c %X "$M/disk2/data/Media/m.mkv")
XA=0   # user xattr via python3 (the sandbox has no setfattr); skipped if the fs refuses it
python3 -c 'import os,sys; os.setxattr(sys.argv[1], "user.tst", b"hello")' "$M/disk2/data/Media/m.mkv" 2>/dev/null && XA=1
run --apply >/dev/null
f="$M/disk1/data/Media/m.mkv"
eq "mode kept" "$(stat -c %a "$f")" 640
eq "mtime kept" "$(stat -c %Y "$f")" "$mt"
eq "atime kept" "$(stat -c %X "$f")" "$at"
if [ "$XA" = 1 ]; then eq "xattr kept" "$(python3 -c 'import os,sys; print(os.getxattr(sys.argv[1], "user.tst").decode())' "$f" 2>&1)" hello; else echo "  (xattr check skipped: fs refuses user xattrs)"; fi

setup destination_exists_not_overwritten
mkf disk2 data/Media/a.mkv 1000 100
mkf disk1 data/Media/a.mkv 500 5
before=$(md5sum <"$M/disk1/data/Media/a.mkv")
out="$(run --apply)"
eq "dest untouched" "$(md5sum <"$M/disk1/data/Media/a.mkv")" "$before"
check "source kept" src disk2 data/Media/a.mkv
echo "$out" | grep -q 'destination already exists' && ok || bad "logged skip"

GATE_PAUSE_OVR='gate_call() { echo gate >>"$R/gate.calls"; while IFS= read -r p; do echo "$p" >>"$R/gate.paths"; case "$p" in
  */pz/*) printf "pause\tcomplete\t%s\n" "$p";; */seed/*) printf "wait\ttorrent not complete\t%s\n" "$p";; *) printf "free\tno torrent\t%s\n" "$p";; esac; done; }'

setup torrent_gate
mkf disk2 data/Media/free/a.mkv 1000 100
mkf disk2 data/Media/pz/b.mkv 1000 99
mkf disk2 data/Media/seed/c.mkv 1000 98
EXTRA_OVR="$GATE_PAUSE_OVR"
out="$(run --apply)"
EXTRA_OVR=""; export EXTRA_OVR
check "free file moved" onglacier data/Media/free/a.mkv
check "paused-owner file moved" onglacier data/Media/pz/b.mkv
check "incomplete torrent waits" src disk2 data/Media/seed/c.mkv
check "incomplete torrent not on glacier" gone data/Media/seed/c.mkv
grep -qx '/data/Media/seed/c.mkv' "$R/gate.paths" && ok || bad "gate gets Deluge-namespace paths: $(cat "$R/gate.paths")"
eq "one pause call (only the pause unit)" "$(wc -l <"$R/pause.calls")" 1
grep -qx '/data/Media/pz/b.mkv' "$R/pause.paths" && ok || bad "pause gets the unit's Deluge paths"
eq "resumed exactly what it paused" "$(cat "$R/resume.hashes")" "hb.mkv"
echo "$out" | grep -q 'torrents-paused=1' && ok || bad "counts paused torrent"
echo "$out" | grep -q 'skipped=1' && ok || bad "counts the waiting file as skipped"

setup pause_order_pause_before_move_resume_after
mkf disk2 data/Media/pz/b.mkv 1000 99
EXTRA_OVR="$GATE_PAUSE_OVR"'
pause_call() { cat >/dev/null; echo "pause src_exists=$([ -f "$M/disk2/data/Media/pz/b.mkv" ] && echo 1 || echo 0)" >>"$R/order"; printf "paused\thX\n"; }
resume_call() { cat >/dev/null; echo "resume src_exists=$([ -f "$M/disk2/data/Media/pz/b.mkv" ] && echo 1 || echo 0) dst=$([ -f "$M/disk1/data/Media/pz/b.mkv" ] && echo 1 || echo 0)" >>"$R/order"; }'
run --apply >/dev/null
EXTRA_OVR=""; export EXTRA_OVR
eq "pause before the move, resume after it" "$(tr '\n' '|' <"$R/order")" "pause src_exists=1|resume src_exists=0 dst=1|"

setup pause_foreign_hash_not_resumed
mkf disk2 data/Media/pz/b.mkv 1000 99
EXTRA_OVR="$GATE_PAUSE_OVR"'
pause_call() { cat >/dev/null; printf "foreign\thUSER\n"; }
resume_call() { cat >"$R/resumed.body"; echo r >>"$R/resume.calls"; }'
run --apply >/dev/null
EXTRA_OVR=""; export EXTRA_OVR
check "file still moves when the owner was paused by the user" onglacier data/Media/pz/b.mkv
check "foreign-paused torrent is never resumed" test ! -e "$R/resume.calls"

setup pause_resume_on_move_failure
mkf disk2 data/Media/pz/b.mkv 1000 99
EXTRA_OVR="$GATE_PAUSE_OVR"'
files_match() { return 1; }'
run --apply >/dev/null; rc=$?
EXTRA_OVR=""; export EXTRA_OVR
eq "failure exit code" "$rc" 1
check "source kept" src disk2 data/Media/pz/b.mkv
eq "resumed after a failed move" "$(cat "$R/resume.hashes")" "hb.mkv"

setup pause_resume_on_skip_open_file
mkf disk2 data/Media/pz/b.mkv 1000 99
# opened only after the pause (planning check passes, the pre-copy re-check sees the handle)
EXTRA_OVR="$GATE_PAUSE_OVR"'
is_open() { [ -e "$R/pause.calls" ]; }'
out="$(run --apply)"
EXTRA_OVR=""; export EXTRA_OVR
check "file opened after pause is not moved" src disk2 data/Media/pz/b.mkv
echo "$out" | grep -q 're-checked before copy' && ok || bad "open check re-run after pause: $out"
eq "resumed after a skipped unit" "$(cat "$R/resume.hashes")" "hb.mkv"

setup pause_resume_on_skip_destination_exists
mkf disk2 data/Media/pz/b.mkv 1000 99
mkf disk1 data/Media/pz/b.mkv 500 5
EXTRA_OVR="$GATE_PAUSE_OVR"
run --apply >/dev/null
EXTRA_OVR=""; export EXTRA_OVR
check "destination clash keeps source" src disk2 data/Media/pz/b.mkv
eq "resumed after destination-exists skip" "$(cat "$R/resume.hashes" 2>/dev/null)" "hb.mkv"

setup pause_call_failure_means_wait
mkf disk2 data/Media/pz/b.mkv 1000 99
EXTRA_OVR="$GATE_PAUSE_OVR"'
pause_call() { cat >/dev/null; return 22; }'
out="$(run --apply)"; rc=$?
EXTRA_OVR=""; export EXTRA_OVR
eq "exit 0 (a wait is not a failure)" "$rc" 0
check "unit left in place" src disk2 data/Media/pz/b.mkv
check "nothing on glacier" gone data/Media/pz/b.mkv
check "no resume when nothing was paused" test ! -e "$R/resume.calls"
echo "$out" | grep -q 'could not pause' && ok || bad "logs the pause failure: $out"
echo "$out" | grep -q 'skipped=1' && ok || bad "counts it as skipped"

setup dry_run_reports_pause_and_never_calls_pause
mkf disk2 data/Media/pz/b.mkv 1000 99
EXTRA_OVR="$GATE_PAUSE_OVR"
out="$(run)"
EXTRA_OVR=""; export EXTRA_OVR
echo "$out" | grep -q 'WOULD MOVE.*\[torrent: pause\]' && ok || bad "dry run line shows [torrent: pause]: $out"
check "dry run: no pause call" test ! -e "$R/pause.calls"
check "dry run: no resume call" test ! -e "$R/resume.calls"
check "dry run: file stays" src disk2 data/Media/pz/b.mkv

setup pause_resumed_by_exit_trap_on_term
mkf disk2 data/Media/pz/b.mkv 1000 99
EXTRA_OVR="$GATE_PAUSE_OVR"'
rsync() { kill -TERM $$; sleep 2; }'
run --apply >/dev/null
EXTRA_OVR=""; export EXTRA_OVR
eq "trap resumed the paused torrent after SIGTERM" "$(cat "$R/resume.hashes" 2>/dev/null)" "hb.mkv"
check "source kept" src disk2 data/Media/pz/b.mkv

setup pause_resume_failure_is_retried_by_trap
mkf disk2 data/Media/pz/b.mkv 1000 99
EXTRA_OVR="$GATE_PAUSE_OVR"'
resume_call() { cat >/dev/null; echo try >>"$R/resume.tries"; return 22; }'
out="$(run --apply)"
EXTRA_OVR=""; export EXTRA_OVR
eq "resume tried per unit and again by the exit trap" "$(wc -l <"$R/resume.tries")" 2
echo "$out" | grep -q 'could not resume' && ok || bad "warns when resume fails"

setup mover_never_removes_torrents
for w in torrent-remove remove_torrent apply=1 'torrent-gate?[^"]*apply'; do grep -q "^[^#]*$w" "$SCRIPT" && bad "script mentions $w" || ok; done

setup torrent_gate_unreachable_fails_safe
mkf disk2 data/Media/a.mkv 1000 100
EXTRA_OVR='gate_call() { cat >/dev/null; return 22; }'
run --apply >/dev/null
EXTRA_OVR=""; export EXTRA_OVR
check "nothing moves when the gate is down" src disk2 data/Media/a.mkv
check "nothing on glacier" gone data/Media/a.mkv

setup torrent_gate_group_waits_if_any_member_waits
mkf disk2 data/Media/rel/a.mkv 1000 100
ln "$M/disk2/data/Media/rel/a.mkv" "$M/disk2/data/Media/seed-link.mkv"
EXTRA_OVR='gate_call() { while IFS= read -r p; do case "$p" in *seed-link*) printf "wait\tnot complete\t%s\n" "$p";; *) printf "pause\tok\t%s\n" "$p";; esac; done; }'
run --apply >/dev/null
EXTRA_OVR=""; export EXTRA_OVR
check "group not split (a)" src disk2 data/Media/rel/a.mkv
check "group not split (link)" src disk2 data/Media/seed-link.mkv

setup noatime_warns_but_works
mkf disk2 data/Media/a.mkv 1000 100
echo "/dev/md2 $M/disk2 xfs rw,noatime 0 0" >"$R/mounts"
out="$(PROC_MOUNTS="$R/mounts" run --apply)"; rc=$?
eq "exit 0" "$rc" 0
echo "$out" | grep -q 'WARN.*noatime' && ok || bad "warns about noatime"
check "still moves (ranking by date added)" onglacier data/Media/a.mkv
out="$(REQUIRE_ATIME=1 PROC_MOUNTS="$R/mounts" run --apply)"; rc=$?
eq "REQUIRE_ATIME=1 aborts" "$rc" 2

setup parity_check_dry_run_goes_ahead_apply_stops
mkf disk2 data/Media/a.mkv 1000 100
printf '#!/bin/sh\necho mdResync=123456\n' >"$R/bin/mdcmd"; chmod +x "$R/bin/mdcmd"
out="$(MDCMD="$R/bin/mdcmd" run)"; rc=$?
eq "dry run exit 0 during parity" "$rc" 0
echo "$out" | grep -q 'WARN: a parity check' && ok || bad "dry run warns about parity: $out"
echo "$out" | grep -q 'WOULD MOVE' && ok || bad "dry run still plans: $out"
out="$(MDCMD="$R/bin/mdcmd" run --apply)"; rc=$?
eq "apply aborts during parity" "$rc" 2
check "apply moved nothing" gone data/Media/a.mkv
printf '#!/bin/sh\necho mdResync=0\n' >"$R/bin/mdcmd"
out="$(MDCMD="$R/bin/mdcmd" run --apply)"; rc=$?
eq "apply runs when no parity check" "$rc" 0
check "moved once parity is done" onglacier data/Media/a.mkv

setup log_dir_made_before_first_log_line
mkf disk2 data/Media/a.mkv 1000 100
echo "/dev/md2 $M/disk2 xfs rw,noatime 0 0" >"$R/mounts"
out="$(PROC_MOUNTS="$R/mounts" ENVX="LOG_DIR=$R/newlogs LOG_FILE=$R/newlogs/g.log" run)"
echo "$out" | grep -q 'No such file' && bad "log write failed: $out" || ok
grep -q 'WARN.*noatime' "$R/newlogs/g.log" 2>/dev/null && ok || bad "preflight WARN reached the log file"

setup ere_escape_leaves_slashes_alone
out="$(bash -c 'source "$1"; ere_escape "/mnt/disk2.x"' _ "$SCRIPT")"
eq "escaped path" "$out" '/mnt/disk2\.x'

setup dry_run_prints_roots
mkf disk2 data/Media/a.mkv 1000 100
out="$(run)"
echo "$out" | grep -q 'allowlist roots: data/Media' && ok || bad "prints allowlist roots"

setup no_python_or_cmp_needed_on_host
for w in python3 python cmp b3sum; do grep -q "^[^#]*\b$w\b" "$SCRIPT" && bad "script uses $w" || ok; done

setup uses_disk_paths_only
mkf disk2 data/Media/a.mkv 1000 100
mkdir -p "$M/user"
run --apply >/dev/null
check "no /mnt/user entry created" test -z "$(ls -A "$M/user")"
! grep -q "/mnt/user" "$SCRIPT" 2>/dev/null && ok || bad "script never references /mnt/user"

# --- evict phase (disk1 -> disk2) -------------------------------------------
evict_cfg() { mkdir -p "$R/boot/config/shares"; printf '%s\n' "${1:-shareExclude=\"disk1\"}" >"$R/boot/config/shares/data.cfg"; }
EVICT_GATE_OVR='gate_call() { echo "keep=${GATE_KEEP:-none}" >>"$R/gate.keep"; while IFS= read -r p; do echo "$p" >>"$R/gate.paths"; case "$p" in
  */dl/*) printf "wait\ttorrent not complete\t%s\n" "$p";; /data/Downloads/*) printf "pause\tcomplete\t%s\n" "$p";; *) printf "free\tno torrent\t%s\n" "$p";; esac; done; }
pause_call() { echo "keep=${GATE_KEEP:-none}" >>"$R/pause.keep"; while IFS= read -r p; do [ -n "$p" ] && echo "$p" >>"$R/pause.paths"; done; echo pause >>"$R/pause.calls"; printf "paused\th%s\n" "$(wc -l <"$R/pause.calls")"; }'
D=data/Downloads/Complete

setup evict_seeding_root_moves_with_pause
evict_cfg
mkf disk1 "$D/Pack/e1.mkv" 300 5
mkf disk1 "$D/Pack/sub/e2.mkv" 300 5
mkf disk1 "$D/unrelated.txt" 10 5
printf 'seeding\t/%s/Pack\n' "$D" >"$R/active.tsv"
EXTRA_OVR="$EVICT_GATE_OVR"
out="$(run --apply)"; rc=$?
EXTRA_OVR=""; export EXTRA_OVR
eq "exit code" "$rc" 0
check "e1 on disk2" src disk2 "$D/Pack/e1.mkv"
check "e2 on disk2" src disk2 "$D/Pack/sub/e2.mkv"
check "e1 gone from disk1" gone "$D/Pack/e1.mkv"
check "file of no torrent stays" onglacier "$D/unrelated.txt"
eq "one pause for the whole torrent" "$(wc -l <"$R/pause.calls")" 1
eq "resumed what it paused" "$(cat "$R/resume.hashes")" "h1"
check "emptied torrent folder removed from disk1" test ! -d "$M/disk1/$D/Pack"
check "folder still holding a file kept" test -d "$M/disk1/$D"
check "share top folder kept" test -d "$M/disk1/data/Downloads"
echo "$out" | grep -q 'per-disk  disk1 -> disk2: 2 file(s), 600 B' && ok || bad "per-disk line for evict: $out"
echo "$out" | grep -q 'evict disk1 -> disk2: moved=2 (600 B)' && ok || bad "evict summary: $out"
grep -q 'off it to disk2' "$R/notify.log" && ok || bad "notify mentions evict: $(cat "$R/notify.log")"

setup evict_seeding_files_held_open_until_pause
evict_cfg
mkf disk1 "$D/Pack/e1.mkv" 300 5
printf 'seeding\t/%s/Pack\n' "$D" >"$R/active.tsv"
EXTRA_OVR="$EVICT_GATE_OVR"'
is_open() { [ ! -e "$R/pause.calls" ]; }'
out="$(run --apply)"
EXTRA_OVR=""; export EXTRA_OVR
check "open-before-pause seeding file still moves" src disk2 "$D/Pack/e1.mkv"

setup evict_still_open_after_pause_stays
evict_cfg
mkf disk1 "$D/Pack/e1.mkv" 300 5
printf 'seeding\t/%s/Pack\n' "$D" >"$R/active.tsv"
EXTRA_OVR="$EVICT_GATE_OVR"'
is_open() { return 0; }'
out="$(run --apply)"
EXTRA_OVR=""; export EXTRA_OVR
check "still-open file stays on disk1" onglacier "$D/Pack/e1.mkv"
check "resumed after the skip" test -s "$R/resume.hashes"

setup evict_downloading_torrent_waits
evict_cfg
mkf disk1 "$D/dl/part.mkv" 300 5
printf 'downloading\t/%s/dl\n' "$D" >"$R/active.tsv"
EXTRA_OVR="$EVICT_GATE_OVR"
out="$(run --apply)"
EXTRA_OVR=""; export EXTRA_OVR
check "downloading data stays" onglacier "$D/dl/part.mkv"
check "never paused" test ! -e "$R/pause.calls"
echo "$out" | grep -q 'waiting-on-torrent=1 unit(s)' && ok || bad "counts the waiting unit: $out"
echo "$out" | grep -q 'downloading 1' && ok || bad "logs root states: $out"

setup evict_hardlink_partner_moves_and_stays_linked
evict_cfg
mkf disk1 "$D/Show.S01/e1.mkv" 300 7
mkdir -p "$M/disk1/data/Media/TV/Show"; ln "$M/disk1/$D/Show.S01/e1.mkv" "$M/disk1/data/Media/TV/Show/e1.mkv"
printf 'seeding\t/%s/Show.S01\n' "$D" >"$R/active.tsv"
EXTRA_OVR="$EVICT_GATE_OVR"
out="$(run --apply)"
EXTRA_OVR=""; export EXTRA_OVR
check "torrent copy on disk2" src disk2 "$D/Show.S01/e1.mkv"
check "library link on disk2" src disk2 data/Media/TV/Show/e1.mkv
check "library link gone from disk1" gone data/Media/TV/Show/e1.mkv
eq "still one inode" "$(stat -c %i "$M/disk2/$D/Show.S01/e1.mkv")" "$(stat -c %i "$M/disk2/data/Media/TV/Show/e1.mkv" 2>/dev/null)"
eq "access time kept" "$(stat -c %X "$M/disk2/data/Media/TV/Show/e1.mkv" 2>/dev/null)" "$((NOW - 7 * DAY))"
echo "$out" | grep -q 'evict disk1 -> disk2: moved=2 (300 B)' && ok || bad "linked bytes counted once: $out"

setup evict_cross_seed_is_one_unit
evict_cfg
mkf disk1 "$D/A/x.mkv" 300 5
mkdir -p "$M/disk1/$D/B"; ln "$M/disk1/$D/A/x.mkv" "$M/disk1/$D/B/x.mkv"
mkf disk1 "$D/B/x.nfo" 10 5
printf 'seeding\t/%s/A\nseeding\t/%s/B\n' "$D" "$D" >"$R/active.tsv"
EXTRA_OVR="$EVICT_GATE_OVR"
run --apply >/dev/null
EXTRA_OVR=""; export EXTRA_OVR
eq "one pause covers both torrents" "$(wc -l <"$R/pause.calls")" 1
check "A on disk2" src disk2 "$D/A/x.mkv"
check "B link on disk2" src disk2 "$D/B/x.mkv"
check "B's own file on disk2" src disk2 "$D/B/x.nfo"

setup evict_blocked_units_stay
evict_cfg
mkf disk1 "$D/C/c.mkv" 300 5
mkdir -p "$M/disk1/data/Sandbox"; ln "$M/disk1/$D/C/c.mkv" "$M/disk1/data/Sandbox/c.mkv"
mkf disk1 "$D/E/e.mkv" 300 5
ln "$M/disk1/$D/E/e.mkv" "$M/disk1/data/odd"$'\n'"name.mkv"
mkf disk1 "$D/F/f.mkv" 300 5
printf 'seeding\t/%s/C\nseeding\t/%s/E\nseeding\t/%s/F\n' "$D" "$D" "$D" >"$R/active.tsv"
EXTRA_OVR="$EVICT_GATE_OVR"
out="$(run --apply)"
EXTRA_OVR=""; export EXTRA_OVR
check "link in a never-touch folder: stays" onglacier "$D/C/c.mkv"
check "never-touch link untouched" test -f "$M/disk1/data/Sandbox/c.mkv"
check "link count mismatch: stays" onglacier "$D/E/e.mkv"
check "clean torrent still moves" src disk2 "$D/F/f.mkv"
echo "$out" | grep -q 'evict left 2 unit(s) on disk1' && ok || bad "reports blocked units: $out"
echo "$out" | grep -q 'never-touch folder' && ok || bad "names the never-touch reason: $out"
echo "$out" | grep -q 'link count does not match' && ok || bad "names the link-count reason: $out"

setup evict_kept_old_copy_of_a_swap_stays
evict_cfg
mkf disk1 "$D/Movie/m.mkv" 300 5
mkf disk1 "$D/Other/o.mkv" 300 5
mkdir -p "$M/disk1/.stubs"; ln "$M/disk1/$D/Movie/m.mkv" "$M/disk1/.stubs/42.held"      # the swap kept its old copy by hard link
printf 'seeding\t/%s/Movie\nseeding\t/%s/Other\n' "$D" "$D" >"$R/active.tsv"
EXTRA_OVR="$EVICT_GATE_OVR"
run --apply >/dev/null
EXTRA_OVR=""; export EXTRA_OVR
check "kept old copy stays on disk1" onglacier .stubs/42.held
check "the torrent file it shares stays too" onglacier "$D/Movie/m.mkv"
check "nothing of it on disk2" test ! -e "$M/disk2/.stubs"
check "another torrent still moves" src disk2 "$D/Other/o.mkv"

# offload_link_case NAME OVERRIDE: Movie gets a link in .stubs (no .held) at some moment, Other never does
offload_link_case() {
  setup "$1"; evict_cfg
  mkf disk1 "$D/Movie/m.mkv" 300 5
  mkf disk1 "$D/Other/o.mkv" 300 5
  mkdir -p "$M/disk1/.stubs"
  printf 'seeding\t/%s/Movie\nseeding\t/%s/Other\n' "$D" "$D" >"$R/active.tsv"
  link_it() { [ -e "$M/disk1/.stubs/43" ] || ln "$M/disk1/$D/Movie/m.mkv" "$M/disk1/.stubs/43"; }
  export D; export -f link_it
  [ -n "$2" ] || link_it
  EXTRA_OVR="$EVICT_GATE_OVR
$2"
  out="$(run --apply)"
  EXTRA_OVR=""; export EXTRA_OVR
  check "the offload's link stays on disk1" onglacier .stubs/43
  check "the file it belongs to stays too" onglacier "$D/Movie/m.mkv"
  check "no copy of the file on disk2" test ! -e "$M/disk2/$D/Movie/m.mkv"
  check "no .stubs on disk2" test ! -e "$M/disk2/.stubs"
  check "another torrent still moves" src disk2 "$D/Other/o.mkv"
}
offload_link_case evict_running_offload_link_stays ''
offload_link_case evict_offload_link_made_after_the_scan 'turbo_on() { link_it; }'
echo "$out" | grep -q 'link outside this unit' && ok || bad "names the late link: $out"
offload_link_case evict_offload_link_made_during_the_copy 'rsync() { command rsync "$@" || return; case "$*" in *Movie*) link_it ;; esac; }'
echo "$out" | grep -q 'source changed during copy' && ok || bad "names the link made during the copy: $out"

setup evict_hot_roots_move_databases_stay
evict_cfg
mkf disk1 data/Documents/notes.txt 100 3
mkf disk1 data/Documents/app/state.db 100 3
mkf disk1 data/ollama-models/blobs/sha256-abc 400 3
mkf disk1 data/Other/keep.txt 100 3
out="$(run --apply)"
check "Documents file on disk2" src disk2 data/Documents/notes.txt
check "model blob on disk2" src disk2 data/ollama-models/blobs/sha256-abc
check "database stays" onglacier data/Documents/app/state.db
check "folder outside the hot list stays" onglacier data/Other/keep.txt
echo "$out" | grep -q 'evict: unit left on disk1 (database or VM disk file)' && ok || bad "names the database rule: $out"

setup evict_too_broad_roots_ignored
evict_cfg
mkf disk1 data/Media/TV/Show/e.mkv 300 5
mkf disk1 data/Downloads/x.mkv 300 5
printf 'seeding\t/data/Media/TV\nseeding\t/data/Downloads\n' >"$R/active.tsv"
EXTRA_OVR="$EVICT_GATE_OVR"
out="$(run --apply)"
EXTRA_OVR=""; export EXTRA_OVR
check "library folder root ignored" onglacier data/Media/TV/Show/e.mkv
check "share folder root ignored" onglacier data/Downloads/x.mkv
eq "two too-broad warnings" "$(echo "$out" | grep -c 'too broad')" 2

setup evict_needs_share_exclusion_to_apply
mkf disk1 data/Documents/notes.txt 100 3
out="$(run --apply)"
check "no exclusion: nothing evicted" onglacier data/Documents/notes.txt
echo "$out" | grep -q 'SKIP evict: disk1 is not excluded' && ok || bad "says why: $out"
evict_cfg 'shareInclude="disk2,disk3"'
run --apply >/dev/null
check "include list without disk1 counts as excluded" src disk2 data/Documents/notes.txt
setup evict_include_list_with_glacier_skips
mkf disk1 data/Documents/notes.txt 100 3
evict_cfg 'shareInclude="disk1,disk2"'
run --apply >/dev/null
check "include list naming disk1: skipped" onglacier data/Documents/notes.txt

setup evict_no_torrent_answer_keeps_torrent_data
evict_cfg
mkf disk1 "$D/Pack/e1.mkv" 300 5
mkf disk1 data/Documents/notes.txt 100 3
EXTRA_OVR="$EVICT_GATE_OVR"'
active_roots_call() { echo "connection refused"; return 7; }'
out="$(run --apply)"
EXTRA_OVR=""; export EXTRA_OVR
check "torrent data stays" onglacier "$D/Pack/e1.mkv"
check "hot roots still move" src disk2 data/Documents/notes.txt
echo "$out" | grep -q 'no answer from the torrent list' && ok || bad "warns: $out"

setup evict_dry_run_moves_nothing_and_frees_room_for_fill
evict_cfg
mkf disk1 data/Documents/big.bin 3000 3
mkf disk1 data/Media/existing.mkv 6500 400
mkf disk2 data/Media/a.mkv 1000 300
out="$(run)"
check "dry run: hot file stays" onglacier data/Documents/big.bin
check "dry run: cold file stays" src disk2 data/Media/a.mkv
echo "$out" | grep -q 'WOULD MOVE  disk1 -> disk2  3.00 KB' && ok || bad "would evict: $out"
echo "$out" | grep -q 'WOULD MOVE  disk2 -> disk1  1.00 KB' && ok || bad "fill counts the room evict frees: $out"
check "dry run sent no notification" test ! -s "$R/notify.log"

setup evict_and_fill_gate_modes
evict_cfg
mkf disk1 "$D/Pack/e1.mkv" 300 5
mkf disk2 data/Media/a.mkv 300 300
printf 'seeding\t/%s/Pack\n' "$D" >"$R/active.tsv"
EXTRA_OVR="$EVICT_GATE_OVR"
run --apply >/dev/null
EXTRA_OVR=""; export EXTRA_OVR
eq "evict gate without keep_seeding, then fill with it" "$(tr '\n' '|' <"$R/gate.keep")" "keep=none|keep=1|"
eq "evict pause without keep_seeding" "$(cat "$R/pause.keep")" "keep=none"
check "fill still ran" onglacier data/Media/a.mkv

setup evict_and_fill_share_the_nightly_cap
evict_cfg
mkf disk1 data/Documents/hot.bin 1000 3
mkf disk2 data/Media/cold.mkv 1000 300
out="$(ENVX="NIGHTLY_CAP_BYTES=1500" run --apply)"
check "evict used the cap first" src disk2 data/Documents/hot.bin
check "fill left with 500 B: cold file waits" src disk2 data/Media/cold.mkv
echo "$out" | grep -q 'fill -> disk1: .*cap left=500 B' && ok || bad "fill sees the leftover cap: $out"

setup evict_respects_destination_limit
evict_cfg
mkf disk2 data/Media/filler.mkv 9000 300
mkf disk1 data/Documents/hot.bin 600 3
ENVX="PHASES=evict" run --apply >/dev/null
check "disk2 would pass 95%: stays" onglacier data/Documents/hot.bin

setup evict_off_with_phases_fill
evict_cfg
mkf disk1 data/Documents/notes.txt 100 3
ENVX="PHASES=fill" run --apply >/dev/null
check "PHASES=fill leaves disk1 data alone" onglacier data/Documents/notes.txt

# --- turbo write ---------------------------------------------------------------
# fake mdcmd: status says no parity check; set appends its args to mdcmd.calls
# (exit $MDFAIL when set); var.ini holds md_write_method.
turbo_setup() { # name var.ini-value|"-"(no file)
  setup "$1"
  mkdir -p "$R/var/local/emhttp" "$R/var/run"
  [ "$2" = - ] || printf 'mdState="STARTED"\nmd_write_method="%s"\n' "$2" >"$R/var/local/emhttp/var.ini"
  printf '#!/bin/sh\ncase "$1" in status) echo mdResync=0 ;; set) echo "$*" >>"%s/mdcmd.calls"; exit ${MDFAIL:-0} ;; esac\n' "$R" >"$R/bin/mdcmd"
  chmod +x "$R/bin/mdcmd"; : >"$R/mdcmd.calls"
}
calls() { tr '\n' '|' <"$R/mdcmd.calls"; }
ST() { echo "$R/var/run/glacier-turbo-write.restore"; }

turbo_setup turbo_on_for_live_copies_then_back auto
mkf disk2 data/Media/a.mkv 1000 100; mkf disk3 data/Media/b.mkv 1000 100
out="$(MDCMD="$R/bin/mdcmd" run --apply)"; rc=$?
eq "exit 0" "$rc" 0
check "moved a" onglacier data/Media/a.mkv
check "moved b" onglacier data/Media/b.mkv
eq "on once, off once" "$(calls)" "set md_write_method 1|set md_write_method 0|"
echo "$out" | grep -q 'turbo write: on for this run (was auto)' && ok || bad "logs turbo on: $out"
echo "$out" | grep -q 'turbo write: off again' && ok || bad "logs turbo off: $out"
check "no restore file left" test ! -e "$(ST)"

turbo_setup turbo_already_on_left_alone 1
mkf disk2 data/Media/a.mkv 1000 100
out="$(MDCMD="$R/bin/mdcmd" run --apply)"
check "moved" onglacier data/Media/a.mkv
eq "never set" "$(calls)" ""
echo "$out" | grep -q 'turbo write: already on, left as is' && ok || bad "says already on: $out"

turbo_setup turbo_dry_run_never_sets auto
mkf disk2 data/Media/a.mkv 1000 100
out="$(MDCMD="$R/bin/mdcmd" run)"
eq "dry run never sets" "$(calls)" ""

turbo_setup turbo_nothing_to_move_never_sets auto
out="$(MDCMD="$R/bin/mdcmd" run --apply)"; rc=$?
eq "exit 0" "$rc" 0
eq "no copy, no set" "$(calls)" ""

turbo_setup turbo_off_by_env 0
mkf disk2 data/Media/a.mkv 1000 100
out="$(MDCMD="$R/bin/mdcmd" ENVX="TURBO_WRITE=0" run --apply)"
check "moved" onglacier data/Media/a.mkv
eq "TURBO_WRITE=0 never sets" "$(calls)" ""

turbo_setup turbo_unreadable_var_ini_left_alone -
mkf disk2 data/Media/a.mkv 1000 100
out="$(MDCMD="$R/bin/mdcmd" run --apply)"
check "still moves" onglacier data/Media/a.mkv
eq "never set" "$(calls)" ""
echo "$out" | grep -q 'WARN  turbo write: cannot read md_write_method' && ok || bad "warns: $out"

turbo_setup turbo_set_fails_still_moves auto
mkf disk2 data/Media/a.mkv 1000 100
out="$(MDFAIL=1 MDCMD="$R/bin/mdcmd" run --apply)"; rc=$?
eq "exit 0" "$rc" 0
check "still moves" onglacier data/Media/a.mkv
eq "tried once, nothing to undo" "$(calls)" "set md_write_method 1|"
echo "$out" | grep -q "WARN  turbo write: .* failed, copying at normal speed" && ok || bad "warns: $out"
check "no restore file left" test ! -e "$(ST)"

turbo_setup turbo_stale_from_killed_run_is_undone 1
echo auto >"$(ST)"                    # a killed run left turbo on (var.ini now reads 1)
out="$(MDCMD="$R/bin/mdcmd" run)"     # even a dry run with nothing to move undoes it
eq "set back to 0" "$(calls)" "set md_write_method 0|"
check "restore file cleared" test ! -e "$(ST)"
echo "$out" | grep -q 'an earlier run left it on' && ok || bad "logs stale undo: $out"

turbo_setup turbo_back_off_when_killed auto
mkf disk2 data/Media/a.mkv 1000 100
out="$(EXTRA_OVR='move_unit() { turbo_on; kill -TERM $$; sleep 5; }' MDCMD="$R/bin/mdcmd" run --apply)"
eq "on, then off from the TERM trap" "$(calls)" "set md_write_method 1|set md_write_method 0|"
check "restore file cleared" test ! -e "$(ST)"

# --- move window (local time) ---------------------------------------------------
setup window_logic
win()  { MOVE_WINDOW="$1" SCRIPT="$SCRIPT" bash -c 'source "$SCRIPT"; in_window "$1"' harness "$2"; }
nwin() { ! win "$@"; }
check "22-06 at 22:00" win 22:00-06:00 2200
check "22-06 at 23:30" win 22:00-06:00 2330
check "22-06 at 05:59" win 22:00-06:00 0559
check "22-06 not at 06:00" nwin 22:00-06:00 0600
check "22-06 not at 14:00" nwin 22:00-06:00 1400
check "01-05 at 03:00" win 01:00-05:00 0300
check "01-05 not at 23:00" nwin 01:00-05:00 2300
check "empty = any time" win "" 1400

setup window_closed_at_start
mkf disk2 data/Media/a.mkv 1000 100
out="$(EXTRA_OVR='local_hhmm() { echo 1400; }' ENVX="MOVE_WINDOW=22:00-06:00" run --apply)"; rc=$?
eq "exit 0" "$rc" 0
check "nothing moved" gone data/Media/a.mkv
echo "$out" | grep -q 'outside the move window 22:00-06:00' && ok || bad "logs window: $out"
grep -q 'stopped: outside 22:00-06:00' "$R/notify.log" && ok || bad "notify says window: $(cat "$R/notify.log")"

setup window_closes_mid_run
mkf disk2 data/Media/a.mkv 1000 100; mkf disk2 data/Media/b.mkv 1000 90; mkf disk3 data/Media/c.mkv 1000 80
# calls: run start, unit a (05:30, inside), unit b (06:00, outside)
out="$(EXTRA_OVR='local_hhmm() { local n; n=$(cat "$R/clk" 2>/dev/null || echo 0); echo $((n + 1)) >"$R/clk"; [ "$n" -lt 2 ] && echo 0530 || echo 0600; }' ENVX="MOVE_WINDOW=22:00-06:00" run --apply)"
check "first unit moved" onglacier data/Media/a.mkv
check "second waits" gone data/Media/b.mkv
check "third waits" gone data/Media/c.mkv
echo "$out" | grep -q 'STOP  outside the move window' && ok || bad "logs stop: $out"

setup window_dry_run_still_plans
mkf disk2 data/Media/a.mkv 1000 100
out="$(EXTRA_OVR='local_hhmm() { echo 1400; }' ENVX="MOVE_WINDOW=22:00-06:00" run)"
echo "$out" | grep -q 'WOULD MOVE' && ok || bad "dry run plans outside the window: $out"

setup window_bad_value
out="$(ENVX="MOVE_WINDOW=10pm-6am" run --apply)"; rc=$?
eq "bad window aborts" "$rc" 2

# --- fill start/stop lines ----------------------------------------------------
setup fill_start_line_not_reached
mkf disk2 data/Media/a.mkv 3000 100; mkf disk3 data/Media/b.mkv 3000 90     # 30% each
out="$(ENVX="FILL_START_PCT=85 FILL_STOP_PCT=75" run --apply)"; rc=$?
eq "exit 0" "$rc" 0
check "a stays" src disk2 data/Media/a.mkv
check "b stays" src disk3 data/Media/b.mkv
echo "$out" | grep -q 'no source disk is over 85%' && ok || bad "logs no fill: $out"

setup fill_drains_to_stop_line
for i in 1 2 3 4 5 6 7 8 9; do mkf disk2 "data/Media/a$i.mkv" 1000 $((200 - i)); done   # disk2 90%
mkf disk3 data/Media/c.mkv 1000 300                                                     # disk3 10%, oldest
out="$(ENVX="FILL_START_PCT=85 FILL_STOP_PCT=75" run --apply)"
eq "disk2 down to 7 files (70%: stops once at or below 75%)" "$(find "$M/disk2" -type f | wc -l | tr -d ' ')" 7
check "oldest disk2 file moved" onglacier data/Media/a1.mkv
check "disk3 under the line stays" src disk3 data/Media/c.mkv
echo "$out" | grep -q 'disk2 is at 90% (over the 85% start line)' && ok || bad "logs start: $out"

setup fill_bad_thresholds
out="$(ENVX="FILL_START_PCT=70 FILL_STOP_PCT=80" run --apply)"; rc=$?
eq "stop above start aborts" "$rc" 2

# --- Plex yield and status file -------------------------------------------------
setup status_file_done
mkdir -p "$R/state"
mkf disk2 data/Media/a.mkv 1000 100
out="$(ENVX="STATE_DIR=$R/state/glacier" run --apply)"
check "a moved" onglacier data/Media/a.mkv
st="$(cat "$R/state/glacier/glacier-status" 2>/dev/null)"
echo "$st" | grep -Eq '^[0-9]+ done phase=fill moved_bytes=1000 yielded_sec=0$' && ok || bad "status line: '$st'"
check "no tmp left" test ! -e "$R/state/glacier/glacier-status.tmp"

setup status_dir_parent_missing
mkf disk2 data/Media/a.mkv 1000 100
out="$(ENVX="STATE_DIR=$R/nope/glacier" run --apply)"
check "a moved" onglacier data/Media/a.mkv
check "no dir made" test ! -e "$R/nope"

setup status_dry_run_writes_nothing
mkdir -p "$R/state"
mkf disk2 data/Media/a.mkv 1000 100
out="$(ENVX="STATE_DIR=$R/state/glacier" run)"
check "no status on a dry run" test ! -e "$R/state/glacier/glacier-status"

setup status_window_stopped
mkdir -p "$R/state"
mkf disk2 data/Media/a.mkv 1000 100
out="$(EXTRA_OVR='local_hhmm() { echo 1400; }' ENVX="STATE_DIR=$R/state/glacier MOVE_WINDOW=22:00-06:00" run --apply)"
st="$(cat "$R/state/glacier/glacier-status" 2>/dev/null)"
echo "$st" | grep -Eq ' stopped .* reason=window$' && ok || bad "status line: '$st'"

setup status_failed
mkdir -p "$R/state"
mkf disk2 data/Media/a.mkv 1000 100
out="$(EXTRA_OVR='rsync() { return 23; }' ENVX="STATE_DIR=$R/state/glacier" run --apply)"
st="$(cat "$R/state/glacier/glacier-status" 2>/dev/null)"
echo "$st" | grep -Eq ' failed .* reason=copy$' && ok || bad "status line: '$st'"

setup plex_busy_yields_then_moves
mkdir -p "$R/state/glacier"; : >"$R/state/glacier/plex-busy"
mkf disk2 data/Media/a.mkv 1000 100
( sleep 3; rm -f "$R/state/glacier/plex-busy" ) &
out="$(ENVX="STATE_DIR=$R/state/glacier YIELD_POLL_SEC=1" run --apply)"; wait
check "a moved after Plex went idle" onglacier data/Media/a.mkv
echo "$out" | grep -q 'YIELD  plex streaming' && ok || bad "logs yield: $out"
echo "$out" | grep -q 'RESUME  plex idle after' && ok || bad "logs resume: $out"
st="$(cat "$R/state/glacier/glacier-status")"
echo "$st" | grep -Eq ' done phase=fill moved_bytes=1000 yielded_sec=[1-9][0-9]*$' && ok || bad "status counts the wait: '$st'"
grep -q 'waited [0-9]* min for Plex' "$R/notify.log" && ok || bad "notify mentions the wait: $(cat "$R/notify.log")"

setup plex_busy_stale_ignored
mkdir -p "$R/state/glacier"; touch -d "@$((NOW - 3600))" "$R/state/glacier/plex-busy"
mkf disk2 data/Media/a.mkv 1000 100
out="$(ENVX="STATE_DIR=$R/state/glacier YIELD_POLL_SEC=1" run --apply)"
check "a moved" onglacier data/Media/a.mkv
echo "$out" | grep -q 'YIELD' && bad "stale file made it wait: $out" || ok

setup plex_busy_until_window_closes
mkdir -p "$R/state/glacier"; : >"$R/state/glacier/plex-busy"
mkf disk2 data/Media/a.mkv 1000 100
# clock: run start 05:58, unit check 05:58, first poll 06:00 (closed)
out="$(EXTRA_OVR='local_hhmm() { local n; n=$(cat "$R/clk" 2>/dev/null || echo 0); echo $((n + 1)) >"$R/clk"; [ "$n" -lt 2 ] && echo 0558 || echo 0600; }' ENVX="STATE_DIR=$R/state/glacier YIELD_POLL_SEC=1 MOVE_WINDOW=22:00-06:00" run --apply)"
check "a waits for the next night" gone data/Media/a.mkv
echo "$out" | grep -q 'while waiting for Plex' && ok || bad "logs stop while waiting: $out"
st="$(cat "$R/state/glacier/glacier-status")"
echo "$st" | grep -Eq ' stopped .* reason=window$' && ok || bad "status line: '$st'"

setup dry_run_ignores_plex_busy
mkdir -p "$R/state/glacier"; : >"$R/state/glacier/plex-busy"
mkf disk2 data/Media/a.mkv 1000 100
out="$(ENVX="STATE_DIR=$R/state/glacier YIELD_POLL_SEC=1" run)"
echo "$out" | grep -q 'WOULD MOVE' && ok || bad "dry run plans: $out"
echo "$out" | grep -q 'YIELD' && bad "dry run waited: $out" || ok

# --- spindown: evict leaves a sleeping, unread disk1 alone --------------------
# spin_files SPUNDOWN SECTORS_NOW [SECTORS_NOTED|-]: disks.ini (disk1 = sdb), diskstats, the noted counter
spin_files() {
  mkdir -p "$R/var/local/emhttp" "$R/var/run" "$R/proc"
  printf '["parity"]\nname="parity"\ndevice="sda"\nspundown="0"\n["disk1"]\nname="disk1"\ndevice="sdb"\nspundown="%s"\n["disk2"]\nname="disk2"\ndevice="sdc"\nspundown="0"\n' "$1" >"$R/var/local/emhttp/disks.ini"
  printf '   8      17 sdb1 10 0 7 0 0 0 0 0 0 0 0\n   8      16 sdb 10 0 %s 0 0 0 0 0 0 0 0\n   8       0 sda 10 0 999 0 0 0 0 0 0 0 0\n' "$2" >"$R/proc/diskstats"
  [ "${3:--}" = - ] || printf 'sdb %s\n' "$3" >"$R/var/run/glacier-reads"
}
noted() { cat "$R/var/run/glacier-reads" 2>/dev/null; }
spin_case() { # name spundown now noted [ENVX] [flag]
  setup "$1"; evict_cfg
  mkf disk1 "$D/Pack/e1.mkv" 300 5
  printf 'seeding\t/%s/Pack\n' "$D" >"$R/active.tsv"
  spin_files "$2" "$3" "$4"
  EXTRA_OVR="$EVICT_GATE_OVR"; out="$(ENVX="${5:-}" run ${6---apply})"; rc=$?; EXTRA_OVR=""; export EXTRA_OVR
}

spin_case evict_idle_disk1_skipped 1 500 500
eq "exit 0" "$rc" 0
check "seeding data left on sleeping disk1" onglacier "$D/Pack/e1.mkv"
check "no torrent paused" test ! -e "$R/pause.calls"
echo "$out" | grep -q 'evict: disk1 is spun down and nothing read it since the last run' && ok || bad "logs idle skip: $out"
eq "counter kept" "$(noted)" "sdb 500"

spin_case evict_runs_when_disk1_was_read 1 900 500
check "moved to disk2" src disk2 "$D/Pack/e1.mkv"
eq "counter noted after the run" "$(noted)" "sdb 900"

spin_case evict_runs_when_disk1_spinning 0 500 500
check "moved to disk2" src disk2 "$D/Pack/e1.mkv"

spin_case evict_runs_without_noted_counter 1 500 -
check "moved to disk2" src disk2 "$D/Pack/e1.mkv"
eq "counter noted" "$(noted)" "sdb 500"

spin_case evict_idle_skip_off_by_env 1 500 500 EVICT_IDLE_SKIP=0
check "moved to disk2" src disk2 "$D/Pack/e1.mkv"

spin_case dry_run_never_notes_counter 1 900 500 "" ""
check "dry run moves nothing" onglacier "$D/Pack/e1.mkv"
eq "counter untouched" "$(noted)" "sdb 500"

spin_case idle_skip_still_fills 1 500 500
mkf disk2 data/Media/old.mkv 1000 100
EXTRA_OVR="$EVICT_GATE_OVR"; out="$(run --apply)"; EXTRA_OVR=""; export EXTRA_OVR
check "fill still runs" onglacier data/Media/old.mkv
check "seeding data still on disk1" onglacier "$D/Pack/e1.mkv"

# --- turbo only for big moves --------------------------------------------------
turbo_setup turbo_small_move_left_off auto
mkf disk2 data/Media/a.mkv 1000 100
out="$(MDCMD="$R/bin/mdcmd" ENVX="TURBO_MIN_BYTES=5000" run --apply)"; rc=$?
eq "exit 0" "$rc" 0
check "moved" onglacier data/Media/a.mkv
eq "never set" "$(calls)" ""
echo "$out" | grep -q 'turbo write: left off for fill, about 1.00 KB planned is under 5.00 KB' && ok || bad "logs left off: $out"

turbo_setup turbo_big_enough_turns_on auto
mkf disk2 data/Media/a.mkv 1000 100; mkf disk3 data/Media/b.mkv 1000 100
out="$(MDCMD="$R/bin/mdcmd" ENVX="TURBO_MIN_BYTES=1500" run --apply)"
eq "on once, off once" "$(calls)" "set md_write_method 1|set md_write_method 0|"

turbo_setup turbo_min_bytes_must_be_a_number auto
out="$(MDCMD="$R/bin/mdcmd" ENVX="TURBO_MIN_BYTES=lots" run --apply)"; rc=$?
eq "aborts" "$rc" 2
echo "$out" | grep -q 'ABORT: TURBO_MIN_BYTES' && ok || bad "says why: $out"

setup tiering_api_is_required
mkf disk2 data/Media/a.mkv 1000 100
out="$(ENVX="TIERING_API=" run --apply)"; rc=$?
eq "aborts" "$rc" 2
echo "$out" | grep -q 'ABORT: set TIERING_API' && ok || bad "says why: $out"
check "nothing moved" src disk2 data/Media/a.mkv

# --- the mover: a live run waits for it ------------------------------------------
setup live_run_waits_for_the_mover
echo 2 >"$R/mover.n"
mkf disk2 data/Media/a.mkv 1000 100
EXTRA_OVR='mover_running() { local n; n="$(cat "$R/mover.n")"; [ "$n" -gt 0 ] || return 1; echo $((n - 1)) >"$R/mover.n"; }'
out="$(ENVX="YIELD_POLL_SEC=0" run --apply)"; rc=$?; EXTRA_OVR=""
eq "exit 0" "$rc" 0
check "moved after the mover" onglacier data/Media/a.mkv
echo "$out" | grep -q 'WAIT  the mover is running' && ok || bad "logs wait: $out"
echo "$out" | grep -q 'RESUME  the mover finished' && ok || bad "logs resume: $out"

setup mover_past_the_window_moves_nothing
mkf disk2 data/Media/a.mkv 1000 100
EXTRA_OVR='mover_running() { : >"$R/closed"; return 0; }
in_window() { [ ! -e "$R/closed" ]; }'
out="$(ENVX="YIELD_POLL_SEC=0" run --apply)"; rc=$?; EXTRA_OVR=""
eq "exit 0" "$rc" 0
check "nothing moved" src disk2 data/Media/a.mkv
echo "$out" | grep -q 'STOP  the mover was still running at the end of the move window' && ok || bad "logs stop: $out"

setup dry_run_goes_ahead_while_the_mover_runs
mkf disk2 data/Media/a.mkv 1000 100
EXTRA_OVR='mover_running() { return 0; }'
out="$(run)"; rc=$?; EXTRA_OVR=""
eq "exit 0" "$rc" 0
echo "$out" | grep -q 'WOULD MOVE' && ok || bad "dry run plans: $out"
echo "$out" | grep -q 'WARN: the mover is running: the dry run goes ahead' && ok || bad "warns: $out"

setup mover_starting_mid_run_is_waited_for
mkf disk2 data/Media/a.mkv 1000 200; mkf disk3 data/Media/b.mkv 1000 100
EXTRA_OVR='mover_running() { [ -f "$M/disk1/data/Media/a.mkv" ] && [ ! -e "$R/mid" ] && { : >"$R/mid"; return 0; }; return 1; }'
out="$(ENVX="YIELD_POLL_SEC=0" run --apply)"; EXTRA_OVR=""
check "a moved" onglacier data/Media/a.mkv
check "b moved after the wait" onglacier data/Media/b.mkv
echo "$out" | grep -q 'WAIT  the mover is running' && ok || bad "waited mid-run: $out"

setup stubs_and_offload_links_never_move
# A tier stub is a sparse file with the media's full size in a hidden .stubs folder, and the
# library file is a symlink into the tierfs mount. Neither may be copied as if it were media
# (a copy would archive a stub as the real file, or read through tierfs and pull from Usenet).
mkf disk2 data/Media/real.mkv 1000 100
mkf disk2 .stubs/id1.mkv 1000 100
mkf disk2 data/Media/.stubs/id2.mkv 1000 100
mkf disk2 data/Media/stubbed.mkv 1000 100 && mv "$M/disk2/data/Media/stubbed.mkv" "$M/disk2/.stubs/id3.mkv"
mkf disk3 .stubs/id4.mkv 1000 100
ln -s "$R/tierfs/fs/id3.mkv" "$M/disk2/data/Media/stubbed.mkv"
ln "$M/disk3/.stubs/id4.mkv" "$M/disk3/.stubs/id4-twin.mkv"
out="$(run --apply)"
check "real file moved" onglacier data/Media/real.mkv
check "stub folder at the disk root stays" src disk2 .stubs/id1.mkv
check "hidden stub folder under a root stays" src disk2 data/Media/.stubs/id2.mkv
check "library symlink stays a symlink" test -L "$M/disk2/data/Media/stubbed.mkv"
check "its stub stays" src disk2 .stubs/id3.mkv
check "hardlinked stubs stay" src disk3 .stubs/id4.mkv
check "nothing from .stubs reached the glacier disk" test -z "$(find "$M/disk1" -path '*.stubs*' -o -name 'id*.mkv' | head -1)"

setup mover_running_reads_the_pid_file
mkdir -p "$R/var/run"
bash -c 'exec -a mover sleep 30' & mpid=$!
sleep 0.2
probe() { SCRIPT="$SCRIPT" ROOT="$R" bash -c 'source "$SCRIPT"; mover_running' >/dev/null 2>&1; }
echo "$mpid" >"$R/var/run/mover.pid"
probe && ok || bad "live mover pid seen"
kill "$mpid" 2>/dev/null; wait "$mpid" 2>/dev/null
probe && bad "dead pid counted as running" || ok
echo "$$" >"$R/var/run/mover.pid"
probe && bad "a pid that is not a mover counted" || ok
rm -f "$R/var/run/mover.pid"
probe && bad "no pid file counted" || ok

echo
echo "glacier tests: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
