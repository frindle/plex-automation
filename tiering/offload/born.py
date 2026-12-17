"""Born-offloaded import (pilot): a movie release found through usenet is imported straight into
the offloaded state. Only its head and tail are downloaded; the middle stays on usenet, served by
tierfs through AltMount. `python -m offload.born --nzb PATH --movie-id N [--dry-run]`.

1. the NZB is checked before anything is downloaded: one posted media file (par2 allowed), no
   RAR, 7z or zip parts, an `.mkv` (or a name that does not say), and every article STATed;
2. `substitute._build` with no old row imports it, writes the stub and a pending manifest marked
   `born`, probes the stub (`stitch.rebuild_blockers`: MKV, one AVC or HEVC video track, an
   encoder for each sound track, cues) and links it into the movie's folder; a failed probe
   discards the import and everything made for it;
   A movie that has a file is upgraded in place when that file is a tiering row: the ordinary
   swap (`_build(..., nohash=True)`), same probe, no hash; the old file is kept for the grace days
   (`substitute._unproven`). Kept identity check: `name_change` (same Plex item). Skipped: none
   else in `_build` assumes the same release or quality.
3. `_complete` asks Radarr to rescan the movie (the same RescanMovie a substitute sends).

The middle is not hashed unless TIERING_BORN_HASH=1 (see `substitute.born_hash`). Movies only.
"""
from __future__ import annotations

import argparse
import io
import logging
import os
import re
import sys
import xml.etree.ElementTree as ET

from . import ops, paths, register, state as st, substitute as sub

log = logging.getLogger(__name__)

# .rar, .r00, .part01.rar, .7z, .zip, .001: parts of an archive, which AltMount may or may not serve
_ARCHIVE = re.compile(r"\.(?:rar|r\d{2,3}|7z|zip|\d{3})$", re.I)


def reject(raw: bytes) -> str | None:
    """Why this NZB is not taken, or None. Reads only the NZB: nothing is downloaded."""
    names = []
    try:
        for _, el in ET.iterparse(io.BytesIO(raw), events=("end",)):
            if el.tag.rsplit("}", 1)[-1] == "file":
                subj = el.get("subject") or ""
                q = re.search(r'"([^"]+)"', subj)
                names.append(q.group(1) if q else subj)
                el.clear()
    except ET.ParseError:
        return "not an NZB"
    data = [n for n in names if ".par2" not in n.lower()]
    if any(_ARCHIVE.search(n.strip()) for n in data):
        return "RAR, 7z or zip parts"
    if len(data) != 1:
        return f"{len(data)} posted files, not one"
    ext = os.path.splitext(data[0].strip())[1].lower()
    if ext not in (".mkv", ""):  # no extension: obfuscated; the imported name is checked again
        return f"{ext} is not .mkv"
    return None


def born_import(db, raw: bytes, title: str, movie: dict, pairs, d: sub.Deps, *, apply=True) -> ops.Result:
    """Check the NZB and, unless `apply` is off, import it into `movie`'s folder (Radarr's movie
    record). The Result's reason says what was done, or why not."""
    why = reject(raw)
    if why:
        return ops.Result(False, None, 0, f"rejected: {why}")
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


def main(argv=None, env=None, deps=None, radarrs=None) -> int:
    ap = argparse.ArgumentParser(prog="offload.born", description=__doc__.split("\n")[0])
    ap.add_argument("--nzb", required=True)
    ap.add_argument("--movie-id", type=int, required=True)
    ap.add_argument("--radarr", type=int, default=0,
                    help="index in TIERING's RADARR_URL list; movie ids are per instance")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(sys.argv[1:] if argv is None else argv)
    e = os.environ if env is None else env
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        from . import runner, wiring
        cfg = runner.Config.from_env(env)
        d = deps or wiring.substitute_deps(cfg, env)
        if radarrs is None:
            radarrs = register.clients_from_env(e)[0]
        if not 0 <= args.radarr < len(radarrs):
            log.error("--radarr %s: %d Radarr instance(s) configured", args.radarr, len(radarrs))
            return 2
        radarrs = [radarrs[args.radarr]]  # the lookup and the rescan both go to this one
        if deps is None:
            from . import notify
            d.notify = notify.notify_from_env(env=e, radarrs=radarrs, sonarrs=[])
        pairs = paths.parse_path_map(e.get("TIERING_ARR_PATH_MAP") or "")
        raw = ops._read_restore_nzb(args.nzb)
        db = st.open_db(cfg.db)
    except Exception as ex:  # noqa: BLE001  # a setting or file that cannot be read
        log.error("settings: %s: %s", type(ex).__name__, ex)
        return 2
    movie = None
    for c in radarrs:
        try:
            movie = c.get(f"/api/v3/movie/{args.movie_id}")
            break
        except register.ArrError as ex:
            log.warning("movie lookup failed: %s", ex)
    if not movie:
        log.error("no Radarr knows movie %s", args.movie_id)
        return 2
    title = re.sub(r"\.nzb(\.gz)?$", "", os.path.basename(args.nzb), flags=re.I)
    res = born_import(db, raw, title, movie, pairs, d, apply=not args.dry_run)
    log.info("%s%s", "dry run: " if args.dry_run else "", res.reason)
    return 0 if res.ok else 1


if __name__ == "__main__":
    sys.exit(main())
