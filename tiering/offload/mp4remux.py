"""TIERING_MP4_REMUX=1: an MP4 chosen for offload is first remuxed (stream copy, no decode) to MKV,
swapped into the library in its place, and offloaded through the Matroska path (stitch.py rebuilds
that with Quick Sync; an MP4's rebuild would need the CPU). Any doubt leaves the MP4 as it is.

remux_row never raises: it returns (outcome, detail), outcome "remuxed", "refused" or "skipped".
The .mp4 is moved aside (not deleted) until the arr, Plex and the DB have taken the .mkv, so a
failure puts it back; there is no moment with neither file.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess

log = logging.getLogger(__name__)

DV_TAGS = ("dvh1", "dvhe", "dvav", "dva1")
DUR_TOL_S = 0.1
SPACE_MARGIN = 1 << 30  # free space beyond the copy itself
ASIDE = ".swapold"


def _run(cmd, run):
    # lowest CPU priority: a remux and its two hash reads take nothing from streams or other work
    r = run(cmd, capture_output=True, text=True, timeout=6 * 3600, preexec_fn=lambda: os.nice(19))
    if r.returncode != 0:
        raise RuntimeError(f"{os.path.basename(cmd[0])} failed rc={r.returncode}")
    return r.stdout


def _hashes(path, run):
    """({stream index: [(size, md5)]}, stream count) of every video (not cover art) and audio packet."""
    out = _run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:V", "-map", "0:a", "-c", "copy",
                "-f", "framemd5", "-"], run)
    per, n = {}, 0
    for ln in out.splitlines():
        if ln.startswith("#tb"):
            n += 1
        elif ln and not ln.startswith("#"):
            f = [x.strip() for x in ln.split(",")]
            per.setdefault(f[0], []).append((f[4], f[5]))
    return per, n


def _probe(path, run):
    return json.loads(_run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json",
                            path], run))


def _is_dv(info) -> bool:
    return any(s.get("codec_type") == "video" and (
        s.get("codec_tag_string") in DV_TAGS
        or any("DOVI" in str(d.get("side_data_type")) for d in s.get("side_data_list") or []))
        for s in info.get("streams") or [])


def _has_dv_config(info) -> bool:
    return any("DOVI configuration" in str(d.get("side_data_type"))
               for s in info.get("streams") or [] if s.get("codec_type") == "video"
               for d in s.get("side_data_list") or [])


def _check(src, dst, run):
    """None when dst carries src's video and audio packets exactly, else the reason."""
    hs, ns = _hashes(src, run)
    hd, nd = _hashes(dst, run)
    if ns != nd:
        return f"stream count {ns} -> {nd}"
    if hs != hd:
        return "packet hashes differ"
    isrc, idst = _probe(src, run), _probe(dst, run)
    if abs(float(isrc["format"]["duration"]) - float(idst["format"]["duration"])) > DUR_TOL_S:
        return "duration differs"
    if _is_dv(isrc) and not _has_dv_config(idst):
        return "Dolby Vision configuration not kept"
    return None


def remux_row(db, row, disk, *, state, notify, plex_idle, run=subprocess.run,
              free=lambda p: shutil.disk_usage(p).free):
    """disk: the row's MP4 on disk. notify(row, share_path) -> arr/Plex dict (notify.notify_from_env);
    plex_idle(row) -> True only when Plex was asked and nobody plays the file."""
    id = row["id"]
    base = os.path.splitext(disk)[0]
    mkv, part = base + ".mkv", base + ".mkv.part"
    share = os.path.splitext(row["lib_path"])[0] + ".mkv"
    if not plex_idle(row):
        return "skipped", "streaming or Plex not answering"
    if os.path.exists(mkv) or os.path.exists(disk + ASIDE):
        return "refused", "an .mkv or a leftover from a swap is already there"
    try:
        size = os.stat(disk).st_size
        if free(os.path.dirname(disk)) < size + max(SPACE_MARGIN, size // 20):
            return "refused", "not enough free space for the copy"
        # video, audio and text subtitles; no cover art, data or timecode streams (Matroska cannot hold them)
        _run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", disk, "-map", "0:V", "-map", "0:a",
              "-map", "0:s?", "-map_chapters", "0", "-map_metadata", "0", "-c", "copy", "-c:s", "srt",
              "-f", "matroska", part], run)
        why = _check(disk, part, run)
    except Exception as e:  # noqa: BLE001
        why = f"{type(e).__name__}: {e}"
    if why:
        try:
            os.remove(part)
        except OSError:
            pass
        return "refused", why
    try:
        st = os.stat(disk)
        shutil.copymode(disk, part)
        try:
            os.chown(part, st.st_uid, st.st_gid)
        except OSError:
            pass
    except OSError:
        pass
    old = row["lib_path"]
    step = "rename"
    try:
        os.rename(disk, disk + ASIDE)
        step = "mkv"
        os.rename(part, mkv)
        step = "db"
        if not state.update_if(db, id, row["state"], lib_path=share):
            raise RuntimeError("row changed state")
        if getattr(state, "note_only_follow", None):
            state.note_only_follow(db, old, share)
        step = "notify"
        out = notify({**row, "lib_path": share}, share) or {}
        if not str(out.get("arr", "")).startswith("RescanMovie") or str(out.get("plex", "")).startswith("failed"):
            raise RuntimeError(f"arr/Plex not told: {out}")
        os.remove(disk + ASIDE)
        return "remuxed", share
    except Exception as e:  # noqa: BLE001
        reason = f"{step}: {type(e).__name__}: {e}"
        try:
            if os.path.exists(disk + ASIDE):
                os.rename(disk + ASIDE, disk)
            if os.path.exists(disk):
                for p in (mkv, part):
                    if os.path.exists(p):
                        os.remove(p)
            if step in ("db", "notify"):
                state.update_if(db, id, row["state"], lib_path=old)
            if step == "notify":
                notify(row, old)  # the arr and Plex look at the .mp4 again
        except Exception as e2:  # noqa: BLE001
            reason += f"; rollback also failed: {type(e2).__name__}"
        return "refused", reason
