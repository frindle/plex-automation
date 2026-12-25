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
# OpenCL also stops at a rebuilt stretch's own SPS: ffmpeg rebuilds the chain and Intel's runtime aborts (rc 134, labs
# 2290/2296). For a listed input the wrapper swaps that branch for tonemap_vaapi (VA-API only, rebuilt cleanly with
# -autoscale 0) and preloads plex-hdr-meta.so: Plex's tonemap_vaapi refuses frames without HDR10 mastering data, which
# Plex's decoder leaves off after a seek (job 1981); the shim hands it the last seen or default data (lab 2301).
# Intel's tone curve ignores the mastering peak and MaxCLL and comes out darker (luma 44 against OpenCL's 76); a GPU
# brightness/contrast step after it (procamp_vaapi b=25 c=1.4) matches OpenCL's picture (lab 2304: luma 79, SSIM 0.91).
# Read errors: a read that fails with EIO on a listed input (a lost stretch tierfs cannot rebuild) makes ffmpeg end that
# input as if the file had ended and exit 0, so Plex keeps a cut-short download or sync as finished. For every listed
# input the wrapper preloads plex-exit-guard.so with PLEX_READ_GUARD=<marker file for the input>: if the demuxer reports a read error (av_read_frame
# returns EIO), the exit code 0 of that run becomes 74, and Plex marks the conversion failed (its queue retries, in software: the wrapper refuses that run while the marker is under 10 min old).
# CPU video encodes (libx264/libx265): refused, exit 74, no transcoder started (Penn, 12-25). Plex's own CPU limit has no
# "none" (0 is unlimited), so Plex would still put one play on the CPU when its GPU slots are full.
# The deploy job builds <this repo>/tiering/offload/plex-exit-guard.c and plex-hdr-meta.c into <Plex appdata> (/config).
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
if [ -r /config/plex-hdr-meta.so ]; then cp -f /config/plex-hdr-meta.so "${T%/*}/.plex-hdr-meta.so.tmp" && mv -f "${T%/*}/.plex-hdr-meta.so.tmp" "${T%/*}/plex-hdr-meta.so"; else rm -f "${T%/*}/plex-hdr-meta.so"; fi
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
# An OpenCL (HDR tone map) chain of a listed input becomes tonemap_vaapi with plex-hdr-meta.so preloaded, when that is
# there: OpenCL stops at the new SPS regardless. Nothing is moved to the CPU.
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
up=0; hit=0; hw=; prev=; ocl=0; rg=
for a; do
  # Plex encodes in software when its GPU slots are full or a GPU run failed: never on this server, that play ends instead
  case $prev:$a in -codec*:libx26[45] | -c:*:libx26[45]) echo "plex-transcoder-wrap: no CPU video encode ($a) on this server" >&2; exit 74 ;; esac
  case $a in *"]hwupload"*) up=1 ;; esac
  case $a in *derive_device=opencl*) ocl=1 ;; esac
  case $prev in
    -i) if [ -z "$L" ] || [ ! -r "$L" ]; then hit=1; else listed "$a"; [ $? = 1 ] || { hit=1; [ -n "$rg" ] || rg="/tmp/plex-read-guard/$(printf %s "$a" | cksum | cut -d" " -f1)"; }; fi ;;
    -hwaccel | -hwaccel:*) hw=$a ;;
  esac
  prev=$a
done
M="$(dirname "$0")/plex-hdr-meta.so"
mode=; tmv=0
if [ "$up" = 1 ]; then
  if [ "$hw" = vaapi ]; then mode=vaapi; [ "$ocl" = 1 ] && [ "$hit" = 1 ] && [ -r "$M" ] && tmv=1
  elif [ "$hit" = 1 ]; then mode=cuda; fi
fi
if [ "$mode" = vaapi ]; then
  n=$#; i=0; ocl=0
  while [ "$i" -lt "$n" ]; do
    a=$1; shift; i=$((i + 1))
    # hwmap to OpenCL, tonemap_opencl (its output format kept), hwmap back: one tonemap_vaapi between the same labels
    if [ "$tmv" = 1 ]; then case $a in *"]tonemap_opencl="*) a=$(printf '%s' "$a" | sed -E 's/\[([^]]+)\]hwmap=derive_device=opencl\[[^]]+\];\[[^]]+\]tonemap_opencl=[^][]*\bformat=([A-Za-z0-9]+)[^][]*\[[^]]+\];\[[^]]+\]hwmap=derive_device=vaapi:reverse=1\[([^]]+)\]/[\1]tonemap_vaapi=format=\2:matrix=bt709:primaries=bt709:transfer=bt709,procamp_vaapi=b=25:c=1.4[\3]/g') ;; esac; fi
    case $a in *derive_device=opencl*) ocl=1 ;; esac  # a graph of another shape keeps OpenCL, and the exit guard below
    [ "$i" = "$n" ] && set -- "$@" -autoscale 0
    set -- "$@" "$a"
  done
elif [ "$mode" = cuda ]; then
  n=$#; i=0
  while [ "$i" -lt "$n" ]; do
    a=$1; shift; i=$((i + 1))
    # $1 is the next original argument only while some remain (the kept ones rotate to the end)
    if [ "$i" -lt "$n" ]; then
      case $a in
        -hwaccel_output_format | -hwaccel_output_format:*)
          if [ "$1" = cuda ]; then shift; i=$((i + 1)); continue; fi ;;
      esac
    fi
    set -- "$@" "$a"
  done
fi
# Plex answers the exit 74 with a software retry (a new process start without -hwaccel): a fresh marker (under 10 min) of
# the guard for this input means the same lost stretch is still there, so the retry fails at once instead of a CPU transcode.
if [ -n "$rg" ]; then
  [ -d /tmp/plex-read-guard ] || { mkdir -p /tmp/plex-read-guard && chmod 1777 /tmp/plex-read-guard; } 2>/dev/null
  if [ -z "$hw" ] && [ -n "$(find "$rg" -mmin -10 2>/dev/null)" ]; then echo "plex-transcoder-wrap: read error on this input a moment ago, no software retry" >&2; exit 74; fi
fi
# OpenCL chains (Quick Sync HDR tone mapping): Intel's runtime aborts at teardown after a finished job (see the init script)
G="$(dirname "$0")/plex-exit-guard.so"; pre=
if [ -r "$G" ] && { [ "$ocl" = 1 ] || [ -n "$rg" ]; }; then
  pre=$G; [ -n "$rg" ] && export PLEX_READ_GUARD="$rg"
  [ "$ocl" != 1 ] && [ "$tmv" = 1 ] && pre="$pre:$M"
elif [ "$tmv" = 1 ]; then pre=$M; fi
[ -n "$pre" ] && { LD_PRELOAD="$pre${LD_PRELOAD:+:$LD_PRELOAD}"; export LD_PRELOAD; }
exec "$real" "$@"
WRAP
} > "$T.tmp"
chmod 755 "$T.tmp" && mv -f "$T.tmp" "$T" && echo "plex-transcoder-wrap: in place"
exit 0
