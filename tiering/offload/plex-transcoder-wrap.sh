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
# Quick Sync (VAAPI) stops at a new SPS the same way (exit 218): rebuilding the chain, ffmpeg's autoscale adds a software
# scale sized from the first chain, which cannot take VA-API frames. Every VAAPI chain therefore gets the output option
# -autoscale 0 and keeps its GPU decode, listed or not (Quick Sync rebuilds carry their own SPS; lab 2279, 12-20: through
# the SPS change the pictures equal a decode to memory on all 2255 frames, 1.1 s of CPU against 33 s for the CPU decode;
# without an SPS change the output is the same packets).
# Quick Sync HDR tone mapping: Plex's OpenCL branch (hwmap opencl, tonemap_opencl, hwmap back) writes the whole output,
# then Plex's bundled Intel compute runtime (24.52) aborts at teardown (reference_tracked_object.h:134, SIGABRT; jobs
# 1979-1981, 12-19) and Plex throws the finished job away and redoes the rest on the CPU. For a chain that uses OpenCL,
# the wrapper preloads plex-exit-guard.so: an abort after the transcoder has chosen its exit code exits with that code.
# (tonemap_vaapi instead failed: Plex's transcoder has no mastering-display data on frames after a seek, job 1981.)
# The deploy job builds <this repo>/tiering/offload/plex-exit-guard.c into <Plex appdata>/plex-exit-guard.so (/config).
# Mount: <this repo>/tiering/offload/plex-transcoder-wrap.sh:/custom-cont-init.d/90-plex-transcoder-wrap.sh:ro
# Env:   TIERING_SPS_LIST=<TIERFS_MOUNT>/plex-sps.list
# Undo: drop the mount and recreate the container (the image's binary is back).
T="/usr/lib/plexmediaserver/Plex Transcoder"
[ -f "$T" ] || { echo "plex-transcoder-wrap: no Plex Transcoder, nothing done"; exit 0; }
# an ELF there is a new binary (first start, or the image was updated): it becomes the real one
[ "$(head -c 4 "$T" | tail -c 3)" = ELF ] && mv -f "$T" "$T.real"
[ -x "$T.real" ] || { echo "plex-transcoder-wrap: no real binary, nothing done"; exit 0; }
# the guard is replaced by rename, never copied over: truncating a library that running transcoders have loaded resets
# their copy of its data, and the next call through it crashes the transcode (a viewer's session, 12-19 00:10, deploy 20)
if [ -r /config/plex-exit-guard.so ]; then cp -f /config/plex-exit-guard.so "${T%/*}/.plex-exit-guard.so.tmp" && mv -f "${T%/*}/.plex-exit-guard.so.tmp" "${T%/*}/plex-exit-guard.so"; else rm -f "${T%/*}/plex-exit-guard.so"; fi
q=$(printf %s "${TIERING_SPS_LIST:-}" | sed "s/'/'\\\\''/g")
{ echo '#!/bin/sh'; echo "L='$q'"; cat <<'WRAP'
# Plex Transcoder wrapper (tiering). A GPU transcode keeps decoded frames on the GPU (-hwaccel_output_format cuda).
# A stretch rebuilt by NVENC carries its own SPS (NVENC cannot write the original's 64-pixel trees); at that SPS the
# decoder makes a new frame pool and the transcoder fails rebuilding its filter chain (exit 218, "Error reinitializing
# filters"). When Plex's chain starts with hwupload anyway, decoding to memory lets the same chain run through the
# switch: hwupload puts the frames back on the GPU. Every other command line goes through unchanged.
# Only inputs in the list L are changed (see the init script): "prefix <dir>/" or "path <file>" lines, matched against
# the input as given and as it resolves. A VAAPI chain (Quick Sync) keeps the GPU decode and gets -autoscale 0 before
# its output (the last argument), whatever its input: ffmpeg then rebuilds the chain at a new SPS without a software scale.
# An OpenCL (HDR tone map) chain of a "path" input still decodes on the CPU: OpenCL stops at the new SPS regardless.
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
up=0; hit=0; path=0; fhd=0; hw=; prev=; ocl=0
for a; do
  case $a in *"]hwupload"*) up=1 ;; esac
  case $a in *derive_device=opencl*) ocl=1 ;; esac
  case $prev in
    -i) if [ -z "$L" ] || [ ! -r "$L" ]; then hit=1; else listed "$a"; case $? in 0) hit=1; path=1 ;; 2) hit=1 ;; esac; fi ;;
    -hwaccel | -hwaccel:*) hw=$a ;;
    -filter_hw_device) fhd=1 ;;
  esac
  prev=$a
done
mode=
if [ "$up" = 1 ]; then
  # shortcut: an OpenCL tone map still stops at a rebuilt stretch's own SPS with or without -autoscale 0 (lab 2290), so a
  # file listed as holding one decodes on the CPU there, as before; drop this once plex-pool-keep.so passes its lab
  if [ "$hw" = vaapi ]; then if [ "$ocl" = 1 ] && [ "$path" = 1 ] && [ "$fhd" = 1 ]; then mode=vaapisw; else mode=vaapi; fi
  elif [ "$hit" = 1 ]; then mode=cuda; fi
fi
if [ "$mode" = vaapi ]; then
  n=$#; i=0
  while [ "$i" -lt "$n" ]; do
    a=$1; shift; i=$((i + 1))
    [ "$i" = "$n" ] && set -- "$@" -autoscale 0
    set -- "$@" "$a"
  done
elif [ -n "$mode" ]; then
  n=$#; i=0
  while [ "$i" -lt "$n" ]; do
    a=$1; shift; i=$((i + 1))
    # $1 is the next original argument only while some remain (the kept ones rotate to the end)
    if [ "$i" -lt "$n" ]; then
      case $mode:$a in
        cuda:-hwaccel_output_format | cuda:-hwaccel_output_format:*)
          if [ "$1" = cuda ]; then shift; i=$((i + 1)); continue; fi ;;
        vaapisw:-hwaccel | vaapisw:-hwaccel:* | vaapisw:-hwaccel_device | vaapisw:-hwaccel_device:* | vaapisw:-hwaccel_output_format | vaapisw:-hwaccel_output_format:*)
          shift; i=$((i + 1)); continue ;;
      esac
    fi
    set -- "$@" "$a"
  done
fi
# OpenCL chains (Quick Sync HDR tone mapping): Intel's runtime aborts at teardown after a finished job (see the init script)
G="$(dirname "$0")/plex-exit-guard.so"
if [ "$ocl" = 1 ] && [ -r "$G" ]; then LD_PRELOAD="$G${LD_PRELOAD:+:$LD_PRELOAD}"; export LD_PRELOAD; fi
exec "$real" "$@"
WRAP
} > "$T.tmp"
chmod 755 "$T.tmp" && mv -f "$T.tmp" "$T" && echo "plex-transcoder-wrap: in place"
exit 0
