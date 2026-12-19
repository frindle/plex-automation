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
# Quick Sync (VAAPI) stops at a new SPS the same way (lab 12-18, exit 218), but there decoding to memory is slower than
# realtime at 4K (21-25 fps), so a listed input decodes on the CPU instead (37-52 fps at 4K): its -hwaccel options go,
# Plex's own -filter_hw_device and hwupload put the frames on the GPU for the scale and encode. Only "path" lines count
# for it (files holding a piece with its own SPS): live rebuilds here keep the original's SPS (libx265; survey 12-17,
# 110 of 110 HEVC files), so offloaded files keep the GPU decode.
# Quick Sync HDR tone mapping: Plex's OpenCL branch (hwmap opencl, tonemap_opencl, hwmap back) writes the whole output,
# then Plex's bundled Intel compute runtime (24.52) aborts at teardown (reference_tracked_object.h:134, SIGABRT; jobs
# 1979-1980, 12-19) and Plex throws the finished job away and redoes the rest on the CPU. tonemap_vaapi does the tone
# mapping on the GPU without OpenCL (github.com/Sparxx947/plex-vaapi-tonemap, issue 3: same abort, fixed on an Arc B580).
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
# the input as given and as it resolves. A VAAPI chain (Quick Sync) decodes on the CPU instead, for "path" lines only.
# shortcut: an offloaded file whose live rebuild cannot keep the SPS stops at that stretch on Quick Sync until Plex
# restarts the transcode; list it as a path when such a stretch is written if it shows up in the stitch reports.
real="$(dirname "$0")/Plex Transcoder.real"
listed() {  # 0: a path line, 2: under a prefix line only, 1: not listed
  r=$(readlink -f "$1" 2>/dev/null) || r=$1; got=1
  while read -r k v; do
    case $k in
      prefix) case $1 in "$v"*) got=2 ;; esac; case $r in "$v"*) got=2 ;; esac ;;
      path) if [ "$1" = "$v" ] || [ "$r" = "$v" ]; then return 0; fi ;;
    esac
  done < "$L"
  return $got
}
up=0; hit=0; path=0; fhd=0; hw=; prev=; in=; tm=0
for a; do
  case $a in *"]hwupload"*) up=1 ;; esac
  case $a in *dovi*) ;; *"]tonemap_opencl="*) tm=1 ;; esac
  case $prev in
    -i) in=$a; if [ -z "$L" ] || [ ! -r "$L" ]; then hit=1; else listed "$a"; case $? in 0) hit=1; path=1 ;; 2) hit=1 ;; esac; fi ;;
    -hwaccel | -hwaccel:*) hw=$a ;;
    -filter_hw_device) fhd=1 ;;
  esac
  prev=$a
done
mode=
if [ "$up" = 1 ]; then
  if [ "$hw" = vaapi ]; then [ "$path" = 1 ] && [ "$fhd" = 1 ] && mode=vaapi; elif [ "$hit" = 1 ]; then mode=cuda; fi
fi
if [ -n "$mode" ]; then
  n=$#; i=0
  while [ "$i" -lt "$n" ]; do
    a=$1; shift; i=$((i + 1))
    # $1 is the next original argument only while some remain (the kept ones rotate to the end)
    if [ "$i" -lt "$n" ]; then
      case $mode:$a in
        cuda:-hwaccel_output_format | cuda:-hwaccel_output_format:*)
          if [ "$1" = cuda ]; then shift; i=$((i + 1)); continue; fi ;;
        vaapi:-hwaccel | vaapi:-hwaccel:* | vaapi:-hwaccel_device | vaapi:-hwaccel_device:* | vaapi:-hwaccel_output_format | vaapi:-hwaccel_output_format:*)
          shift; i=$((i + 1)); continue ;;
      esac
    fi
    set -- "$@" "$a"
  done
fi
# Quick Sync tone mapping through OpenCL aborts at teardown after writing everything (see the init script), and Plex then
# redoes the end on the CPU: tonemap_vaapi replaces that branch. It needs the frames' mastering-display metadata (without
# it: no frames at all), so only an input whose first frame carries it changes; the probe runs once per file version.
if [ "$tm" = 1 ] && [ -n "$in" ]; then
  c="/tmp/plex-tonemap-md/$(printf '%s|%s' "$in" "$(stat -Lc %s:%Y "$in" 2>/dev/null)" | md5sum | cut -c1-32)"
  if [ ! -f "$c" ]; then
    mkdir -p "${c%/*}"
    if timeout 20 "$real" -nostdin -hide_banner -loglevel info -i "$in" -map 0:v:0 -frames:v 1 -vf showinfo -f null - \
      2>&1 | grep -qi 'mastering display'; then echo y > "$c"; else echo n > "$c"; fi
  fi
  if [ "$(cat "$c" 2>/dev/null)" = y ]; then
    n=$#; i=0
    while [ "$i" -lt "$n" ]; do
      a=$1; shift; i=$((i + 1))
      case $a in *"]tonemap_opencl="*) a=$(printf '%s' "$a" | sed -E 's/\[([^]]+)\]hwmap=derive_device=opencl\[[^]]+\];\[[^]]+\]tonemap_opencl=[^][]*\bformat=([A-Za-z0-9]+)[^][]*\[[^]]+\];\[[^]]+\]hwmap=derive_device=vaapi:reverse=1\[([^]]+)\]/[\1]tonemap_vaapi=format=\2:matrix=bt709:primaries=bt709:transfer=bt709[\3]/g') ;; esac
      set -- "$@" "$a"
    done
  fi
fi
exec "$real" "$@"
WRAP
} > "$T.tmp"
chmod 755 "$T.tmp" && mv -f "$T.tmp" "$T" && echo "plex-transcoder-wrap: in place"
exit 0
