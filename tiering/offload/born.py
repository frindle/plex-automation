"""Born-offloaded import (pilot): a movie release found through usenet is imported straight into
the offloaded state. Only its head and tail are downloaded; the middle stays on usenet, served by
tierfs through AltMount. `python -m offload.born --nzb PATH --movie-id N [--dry-run]`.

1. the NZB is checked before anything is downloaded: either one posted media file (an `.mkv`, or
   a name that does not say) or a RAR volume set (AltMount streams stored RARs; a passworded one
   is refused after a peek at the first volume), with only small extras (nfo, srr, sfv, subtitles,
   a sample, par2) beside it; no 7z, zip or numbered splits, no two media files; and every
   article STATed;
2. `substitute._build` with no old row imports it, writes the stub and a pending manifest marked
   `born`, probes the stub (`stitch.rebuild_blockers`: MKV, one AVC, HEVC or AV1 video track, an
   encoder for each sound track, cues) and links it into the movie's folder; a failed probe
   discards the import and everything made for it;
   A movie that has a file is upgraded in place when that file is a tiering row: the ordinary
   swap (`_build(..., nohash=True)`), same probe, no hash; the old file is kept for the grace days
   (`substitute._unproven`). Kept identity check: `name_change` (same Plex item). Skipped: none
   else in `_build` assumes the same release or quality.
3. `_complete` asks Radarr to rescan the movie (the same RescanMovie a substitute sends).
4. The upgraded file keeps the old name, so Radarr's moviefile would still show the old quality.
   After a good import `_set_quality` sends its own RescanMovie (queued behind the one above),
   waits for it, then writes the release's quality (the `--release-json` file, or the NZB's
   `.json` sidecar) onto the moviefile. A failure there ends the run with 3; `--quality-only`
   then does this step alone.

`--sonarr I --episode-id N` replaces an episode's file the same way, never adds one: its show has the
tag `2160p` in Sonarr, and `substitute.uhd_why` and `_same_sound` hold the new file to HEVC, 2160p,
English 5.1 and nothing worse than ours.

The middle is not hashed unless TIERING_BORN_HASH=1 (see `substitute.born_hash`).

`--backup-nzb FILE` (a movie, with TIERING_SHORT_START_S on): another release, stored as the new row's backup, and the
import keeps only the short start. Refused (NOT_SHORT) when somebody watched the movie lately or that release is not
usable: never the longer start instead, whose download nobody booked.

`--small` (a movie, with TIERING_FULLY_REMOTE on): only the smallest part is downloaded, once three whole copies were found
and opened (shortstart.gather). Without them, or when somebody watched the movie lately, nothing is changed: exit 5.
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import os
import re
import sys
import time
import xml.etree.ElementTree as ET

from . import ops, paths, register, shortstart, state as st, substitute as sub

log = logging.getLogger(__name__)

_RAR = re.compile(r"\.(?:rar|r\d{2,3})$", re.I)  # .rar, .part01.rar, .r00
_OTHER_ARCHIVE = re.compile(r"\.(?:7z|zip|\d{3})$", re.I)  # AltMount is not proven on these here
_EXTRAS = (".nfo", ".srr", ".sfv", ".txt", ".jpg", ".jpeg", ".png", ".url", ".srt", ".idx", ".sub")
_SAMPLE = re.compile(r"(?<![a-z0-9])sample(?![a-z0-9])", re.I)
NOT_SHORT = "no short start"
NOT_SMALL_RC = 5
NO_ROOM_RC = 6
TAG = "2160p"  # the owner sets it on a show in Sonarr: without it no 2160p episode is downloaded


def _names(raw: bytes) -> list[str]:
    """The posted file names of an NZB; ET.ParseError if it is not one."""
    names = []
    for _, el in ET.iterparse(io.BytesIO(raw), events=("end",)):
        if el.tag.rsplit("}", 1)[-1] == "file":
            subj = el.get("subject") or ""
            q = re.search(r'"([^"]+)"', subj)
            names.append(q.group(1) if q else subj)
            el.clear()
    return names


def reject(raw: bytes) -> str | None:
    """Why this NZB is not taken, or None. Reads only the NZB: nothing is downloaded."""
    try:
        names = _names(raw)
    except ET.ParseError:
        return "not an NZB"
    data = [n.strip() for n in names if ".par2" not in n.lower()]
    if any(_OTHER_ARCHIVE.search(n) for n in data):
        return "7z, zip or numbered parts"
    rars = [n for n in data if _RAR.search(n)]
    rest = [n for n in data if n not in rars and not _SAMPLE.search(n)]  # a sample is ignored
    rest = [n for n in rest if os.path.splitext(n)[1].lower() not in _EXTRAS]
    if rars:
        return "RAR parts with other files" if rest else None
    data = rest
    if len(data) != 1:
        return f"{len(data)} posted files, not one"
    ext = os.path.splitext(data[0])[1].lower()
    if ext not in (".mkv", ""):  # no extension: obfuscated; the imported name is checked again
        return f"{ext} is not .mkv"
    return None


def born_import(db, raw: bytes, title: str, movie: dict, pairs, d: sub.Deps, *, apply=True) -> ops.Result:
    """Check the NZB and, unless `apply` is off, import it into `movie`'s folder (Radarr's movie
    record). The Result's reason says what was done, or why not."""
    why = reject(raw)
    if why:
        return ops.Result(False, None, 0, f"rejected: {why}")
    if d.peek and any(_RAR.search(n) for n in _names(raw)):
        if d.peek(raw) == "encrypted":  # "unknown" goes on: the peek fails open
            return ops.Result(False, None, 0, "rejected: passworded RAR")
    got = d.stat_raw(raw)  # qualify.stat_nzb_bytes: every article, on every provider
    if got != "ok":
        return ops.Result(False, None, 0, f"rejected: articles {got}")
    folder = register.map_path(str(movie.get("path") or ""), pairs)
    if not folder:
        return ops.Result(False, None, 0, "the movie has no folder")
    old = None
    if movie.get("hasFile"):  # upgraded in place: the tiering row that is its file is swapped
        lib = register.map_path(str((movie.get("movieFile") or {}).get("path") or ""), pairs)
        old = st.by_path(db, lib) if lib else None
        if old is None:
            return ops.Result(False, None, 0, "the movie's file is not a tiering row")
        if old["state"] not in ("offloaded", "failed", "whole"):
            return ops.Result(False, old["state"], 0, f"the movie's row is {old['state']}, not swappable")
    if not apply:
        if old:
            return ops.Result(True, None, 0, f"would upgrade {old['id']} with {title} and rescan movie {movie.get('id')}")
        return ops.Result(True, None, 0, f"would import {title} into {folder} and rescan movie {movie.get('id')}")
    if old:
        with ops._id_lock(db, old["id"]) as mine:
            if not mine:
                return ops.Result(False, None, 0, ops._BUSY)
            res = sub._build(db, old["id"], {"title": title, "source": "born", "path": None, "nzb": raw},
                             d, nohash=True)
        return ops.Result(res.ok, "offloaded" if res.ok else None, 0,
                          f"upgraded {old['id']}" if res.ok else res.reason)
    id = ops.new_id(db)
    facts = {"title": movie.get("title"), "year": movie.get("year"), "imdb_id": movie.get("imdbId"),
             "kind": "movie"}
    pick = {"title": title, "source": "born", "path": None, "nzb": raw}
    with ops._id_lock(db, id) as mine:
        if not mine:
            return ops.Result(False, None, 0, ops._BUSY)
        res = sub._build(db, id, pick, d, born={"dir": folder, "row": facts})
    return ops.Result(res.ok, "offloaded" if res.ok else None, 0, f"imported as {id}" if res.ok else res.reason)


def other_why(raw: bytes, other: bytes, d: sub.Deps) -> str | None:
    """Why `other` could not fill a lost stretch of the release `raw`, or None."""
    from .qualify import content_key
    if content_key(other) == content_key(raw):
        return "the same upload"
    return reject(other) or (None if (got := d.stat_raw(other)) == "ok" else f"articles {got}")


def _short_why(db, cfg, movie: dict, pairs, raw: bytes, other: bytes | None, d: sub.Deps) -> str | None:
    """Why the import `raw` of `movie` may not keep only the short start with `other` as its backup (None: only its smallest
    part), or None. A movie without a file has no plays."""
    if not (cfg.short_start_s if other else cfg.fully_remote):
        return "TIERING_SHORT_START_S is off" if other else "TIERING_FULLY_REMOTE is off"
    if movie.get("hasFile"):
        row = st.by_path(db, register.map_path(str((movie.get("movieFile") or {}).get("path") or ""), pairs) or "")
        if why := shortstart.unquiet(db, (row or {}).get("rating_key"), time.time()):
            return why
    return other and (why := other_why(raw, other, d)) and f"the other release: {why}"


def _release(nzb: str, side: str | None) -> tuple[str, dict | None]:
    """(the release's name, its fields or None) for an NZB file. The row's release name is what every later quality
    check reads (codec, HDR, Remux words): the release's own name when its file gives one, since a batch names the
    NZB file by a key."""
    title = re.sub(r"\.nzb(\.gz)?$", "", os.path.basename(nzb), flags=re.I)
    try:
        with open(side or re.sub(r"\.nzb(\.gz)?$", "", nzb, flags=re.I) + ".json") as f:
            rel = json.load(f)
        if not isinstance(rel, dict):
            raise ValueError
    except (OSError, ValueError):  # missing or unreadable: the import still counts
        return title, None
    scene = rel.get("sceneName")
    return scene.strip() if isinstance(scene, str) and scene.strip() else title, rel


def episode(c, eid: int) -> tuple[dict, str | None]:
    """(the episode in the shape of Radarr's movie record, why it is not to be replaced or None)."""
    ep = c.get(f"/api/v3/episode/{eid}", includeEpisodeFile="true")
    show, f = c.get(f"/api/v3/series/{ep['seriesId']}"), ep.get("episodeFile") or {}
    tag = {t["id"] for t in c.get("/api/v3/tag") or [] if (t.get("label") or "").lower() == TAG}
    tagged = bool(tag & set(show.get("tags") or []))
    if not tagged and not str(f.get("path")).lower().endswith(".avi"):  # an .avi: `substitute.avi_why` is its bar
        why = f"its show does not have the tag {TAG}"
    elif not f.get("path"):
        why = "it has no file"
    else:
        same = c.get("/api/v3/episode", seriesId=show["id"], seasonNumber=ep["seasonNumber"]) or []
        why = "its file holds several episodes" if sum(e.get("episodeFileId") == f["id"] for e in same) != 1 else None
    return {"id": eid, "series": show["id"], "tagged": tagged, "path": show.get("path"), "hasFile": bool(f.get("path")), "movieFile": f}, why


_DONE = ("completed", "failed", "aborted")


def _set_quality(c, movie_id: int, rel: dict, sleep, clock, timeout: float = 600.0, every: float = 5.0,
                 series: int | None = None) -> str | None:
    """Rescan the movie, wait for that command, then put `rel`'s non-empty values on its moviefile.
    With `series` it is that show's episode `movie_id`. None when done, else a short reason (no titles or paths)."""
    kind, scan = ("movie", {"name": "RescanMovie", "movieId": movie_id}) if series is None else (
        "episode", {"name": "RescanSeries", "seriesId": series})
    try:
        cid = (c.post("/api/v3/command", scan) or {}).get("id")
        if cid is None:
            return "rescan command not accepted"
        end = clock() + timeout
        while True:
            status = (c.get(f"/api/v3/command/{cid}") or {}).get("status")
            if status in _DONE:
                break
            if clock() >= end:
                return "rescan timed out"
            sleep(every)
        if status != "completed":
            return f"rescan {status}"
        it = c.get(f"/api/v3/{kind}/{movie_id}")
        fid = (it.get(f"{kind}File") or {}).get("id") or it.get(f"{kind}FileId")  # a rescan can change it
        if not fid:
            return f"the {kind} has no file after the rescan"
        mf = c.get(f"/api/v3/{kind}file/{fid}")
        mf.update({k: v for k, v in rel.items() if v})
        c.put(f"/api/v3/{kind}file/{fid}", mf)
        log.info("%s %s: quality set to %s", kind, movie_id, (mf.get("quality") or {}).get("quality", {}).get("name"))
    except (register.ArrError, AttributeError, TypeError) as ex:
        return f"{type(ex).__name__} {ex}" if isinstance(ex, register.ArrError) else "unexpected arr answer"
    return None


def main(argv=None, env=None, deps=None, radarrs=None, sleep=time.sleep, clock=time.monotonic) -> int:
    ap = argparse.ArgumentParser(prog="offload.born", description=__doc__.split("\n")[0])
    ap.add_argument("--nzb", required=True)
    one = ap.add_mutually_exclusive_group(required=True)
    one.add_argument("--movie-id", type=int)
    one.add_argument("--episode-id", type=int, help=f"replace this episode's file; its show has the tag {TAG} in Sonarr, or the file is an .avi")
    ap.add_argument("--radarr", "--sonarr", type=int, default=0,
                    help="index in TIERING's RADARR_URL (SONARR_URL) list; ids are per instance")
    ap.add_argument("--release-json", help="Radarr release fields (quality, releaseGroup) for the moviefile; "
                    "default: the NZB's .json sidecar")
    ap.add_argument("--backup-nzb", help="another release of the movie: stored as its backup, and only the short start "
                    "(TIERING_SHORT_START_S) is kept locally")
    ap.add_argument("--small", action="store_true", help="download only the smallest part (TIERING_FULLY_REMOTE), or exit 5")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--quality-only", action="store_true",
                    help="the import is done (exit 3 last time): set only the moviefile's quality")
    args = ap.parse_args(sys.argv[1:] if argv is None else argv)
    tv = args.episode_id is not None
    kind, item, arr = ("episode", args.episode_id, "Sonarr") if tv else ("movie", args.movie_id, "Radarr")
    e = os.environ if env is None else env
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        from . import runner, wiring
        cfg = runner.Config.from_env(env)
        d = deps or wiring.substitute_deps(cfg, env)
        if radarrs is None:
            radarrs = register.clients_from_env(e)[1 if tv else 0]
        if not 0 <= args.radarr < len(radarrs):
            log.error("--%s %s: %d %s instance(s) configured", arr.lower(), args.radarr, len(radarrs), arr)
            return 2
        radarrs = [radarrs[args.radarr]]  # the lookup and the rescan both go to this one
        if deps is None:
            from . import notify
            d.notify = notify.notify_from_env(env=e, radarrs=[] if tv else radarrs, sonarrs=radarrs if tv else [])
        pairs = paths.parse_path_map(e.get("TIERING_ARR_PATH_MAP") or "")
        raw = ops._read_restore_nzb(args.nzb)
        other = ops._read_restore_nzb(args.backup_nzb) if args.backup_nzb else None
        db = st.open_db(cfg.db)
    except Exception as ex:  # noqa: BLE001  # a setting or file that cannot be read
        log.error("settings: %s: %s", type(ex).__name__, ex)
        return 2
    movie = why = None
    for c in radarrs:
        try:
            movie, why = episode(c, item) if tv else (c.get(f"/api/v3/movie/{item}"), None)
            break
        except (register.ArrError, KeyError, TypeError, AttributeError) as ex:
            log.warning("%s lookup failed: %s", kind, ex)
    if not movie:
        log.error("no %s knows %s %s", arr, kind, item)
        return 2
    if why and not args.quality_only:
        log.error("episode %s is not replaced: %s", item, why)
        return 1
    title, rel = _release(args.nzb, args.release_json)
    if (other or args.small) and not args.quality_only:
        if why := "movies only" if tv else _short_why(db, cfg, movie, pairs, raw, other, d):
            log.info("%s: %s", NOT_SHORT, why)
            return NOT_SMALL_RC if args.small else 1
        if other:
            d.head_min_s, d.backup = cfg.short_start_s, (other, _release(args.backup_nzb, None)[0])
        d.small = args.small
    if not args.quality_only:  # else a second import would swap the row that already holds this release
        res = born_import(db, raw, title, movie, pairs, d, apply=not args.dry_run)
        log.info("%s%s", "dry run: " if args.dry_run else "", res.reason)
        if not res.ok:
            return NO_ROOM_RC if res.reason == sub.NO_ROOM else NOT_SMALL_RC if sub.NOT_SMALL in (res.reason or "") else 1
    if args.dry_run:
        return 0
    if rel is None:
        log.warning("quality: no usable release file; quality not set")
        return 0
    why = _set_quality(radarrs[0], item, rel, sleep, clock, series=movie["series"] if tv else None)
    if why:
        log.error("%s %s imported, quality not set: %s", kind, item, why)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
