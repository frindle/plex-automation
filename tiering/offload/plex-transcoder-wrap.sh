#!/usr/bin/with-contenv bash
# linuxserver custom init for the Plex container (tiering): runs on every container start, before Plex starts.
# Puts the wrapper below in front of "Plex Transcoder" (the image's binary becomes "Plex Transcoder.real").
# Why: a stretch a live rebuild made on the GPU (NVENC) carries its own SPS, and a full-GPU transcode, which keeps
# frames on the GPU, stops there (exit 218, "Error reinitializing filters"; labs 12-13). Plex's GPU chain starts
# with hwupload anyway, so decoding to memory runs through; every other command line goes through unchanged.
# Only inputs tiering lists in TIERING_SPS_LIST (${TIERFS_MOUNT}/plex-sps.list, written by the runner) are changed:
# offloaded files (a live rebuild may land while they play) and whole files holding a rebuilt piece with its own SPS.
# Decoding to memory costs the stream about 0.7 of a core at 4K (0.14 at 1080p), so every other file keeps the GPU
# path. With no list configured or readable, every GPU chain is changed (plays, at that cost).
# Mount: <this repo>/tiering/offload/plex-transcoder-wrap.sh:/custom-cont-init.d/90-plex-transcoder-wrap.sh:ro
# Env:   TIERING_SPS_LIST=<TIERFS_MOUNT>/plex-sps.list
# Undo: drop the mount and recreate the container (the image's binary is back).
T="/usr/lib/plexmediaserver/Plex Transcoder"
[ -f "$T" ] || { echo "plex-transcoder-wrap: no Plex Transcoder, nothing done"; exit 0; }
# an ELF there is a new binary (first start, or the image was updated): it becomes the real one
[ "$(head -c 4 "$T" | tail -c 3)" = ELF ] && mv -f "$T" "$T.real"
[ -x "$T.real" ] || { echo "plex-transcoder-wrap: no real binary, nothing done"; exit 0; }
q=$(printf %s "${TIERING_SPS_LIST:-}" | sed "s/'/'\\\\''/g")
{ echo '#!/bin/sh'; echo "L='$q'"; cat <<'WRAP'
# Plex Transcoder wrapper (tiering). A GPU transcode keeps decoded frames on the GPU (-hwaccel_output_format cuda).
# A stretch rebuilt by NVENC carries its own SPS (NVENC cannot write the original's 64-pixel trees); at that SPS the
# decoder makes a new frame pool and the transcoder fails rebuilding its filter chain (exit 218, "Error reinitializing
# filters"). When Plex's chain starts with hwupload anyway, decoding to memory lets the same chain run through the
# switch: hwupload puts the frames back on the GPU. Every other command line goes through unchanged.
# Only inputs in the list L are changed (see the init script): "prefix <dir>/" or "path <file>" lines, matched against
# the input as given and as it resolves.
real="$(dirname "$0")/Plex Transcoder.real"
listed() {
  r=$(readlink -f "$1" 2>/dev/null) || r=$1
  while read -r k v; do
    case $k in
      prefix) case $1 in "$v"*) return 0 ;; esac; case $r in "$v"*) return 0 ;; esac ;;
      path) if [ "$1" = "$v" ] || [ "$r" = "$v" ]; then return 0; fi ;;
    esac
  done < "$L"
  return 1
}
up=0; hit=0; prev=
for a; do
  case $a in *"]hwupload"*) up=1 ;; esac
  if [ "$prev" = -i ] && { [ -z "$L" ] || [ ! -r "$L" ] || listed "$a"; }; then hit=1; fi
  prev=$a
done
if [ "$up" = 1 ] && [ "$hit" = 1 ]; then
  n=$#; i=0
  while [ "$i" -lt "$n" ]; do
    a=$1; shift; i=$((i + 1))
    case $a in
      -hwaccel_output_format | -hwaccel_output_format:*)
        # $1 is the next original argument only while some remain (the kept ones rotate to the end)
        if [ "$i" -lt "$n" ] && [ "$1" = cuda ]; then shift; i=$((i + 1)); continue; fi ;;
    esac
    set -- "$@" "$a"
  done
fi
exec "$real" "$@"
WRAP
} > "$T.tmp"
chmod 755 "$T.tmp" && mv -f "$T.tmp" "$T" && echo "plex-transcoder-wrap: in place"
exit 0
