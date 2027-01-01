"""Walk the Radarr library and upgrade offloaded movies to usenet Remux releases with offload.born.
`python -m offload.born_batch [--radarr I] [--limit K] [--apply] [--local] (--tag LABEL | --keep) [--state PATH]`
--local also takes movies whose file is local (a whole row): born swaps it for the offloaded Remux
and keeps the local original for the grace days.

--tag LABEL (a Radarr tag, looked up case-insensitively) is the only way to a Remux: just the movies
carrying it, the best Remux that loses nothing against our file, of any size. Without the tag a movie
gets the copy closest to ours that loses nothing, else the smallest upgrade, and a Remux only when nothing else will do. A waiting tagged movie is retried at every run; removing
the tag changes nothing for a movie already done.

--keep takes any usenet copy that loses nothing against our file (pickrules.judge: resolution,
channels, lossless, Atmos, HDR/DV, cut, English audio, no hardsub, not smaller), Remux or not, and
also movies whose file is already a Remux, so the movie can be offloaded without a whole download.

Per movie (smallest file first): the interactive search is filtered by pickrules.judge (--tag: to
Remux releases); the best three are read as NZBs only,
and the first that `born.reject` accepts and born takes is the pick. Default is a dry run: picks are
recorded and their NZBs kept for a later --apply. Logs name ids, sizes and short reasons only.
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import re
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone

from . import arrgrabs, born, newznab, paths, pickrules, register as reg, substitute as sub, wiring

log = logging.getLogger(__name__)
RETRY_AFTER = timedelta(days=14)


def hdr_need(t):
    t = (t or "").upper()
    need = set()
    if "DV" in t:
        need.add("DV")
    if "HDR10PLUS" in t or "HDR10+" in t:
        need.add("HDR10+")
    if "HDR" in t or "PQ" in t:
        need.add("HDR")
    return need


def qual(x):
    return ((x.get("quality") or {}).get("quality") or {})


def _fetch(url, guid=None):
    e = os.environ
    state = e.get("TIERING_NEWZNAB_STATE") or (
        e.get("TIERING_DB") and wiring._beside_db(e, "newznab_state.json"))
    if not state:
        raise newznab.NzbRefused("no state file, so no list of downloaded NZBs: nothing is downloaded")
    store = newznab.NzbStore(state)
    store.arr_taken = lambda: arrgrabs.taken(e)
    return store.fetch(url, guid, lambda: _download(url))


def _download(url):
    # newznab's User-Agent: indexers behind Cloudflare answer urllib's default with 403 (error 1010)
    rq = urllib.request.Request(url, headers={"User-Agent": newznab.USER_AGENT})
    raw = urllib.request.urlopen(rq, timeout=120).read()  # the NZB only, small
    return gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw


def _save(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _skip(entry, apply, now, tagged=False):
    s = (entry or {}).get("status")
    if s == "done":
        return True
    if s in ("refused", "no_remux", "no_keep") and not tagged:  # a tagged movie that waits is tried at every run
        try:
            return now - datetime.fromisoformat(entry["at"]) < RETRY_AFTER
        except (KeyError, ValueError):
            return False
    return s in ("picked", "quality") and not apply  # a dry run has nothing more to say about a pick


YEAR = re.compile(r"(?<![0-9])(?:19|20)[0-9]{2}(?![0-9])")


def _listed(c, m):
    """Radarr's usenet listings that are this movie: an indexer may file another film under its id
    (12-19: "Once (2007)" was offered for a Taylor Swift concert)."""
    alts = [a.get("title") for a in m.get("alternateTitles") or [] if a.get("title")]

    def same(t):  # a name with no year at all ("TMZ.Investigates...1080p") must be the exact title
        return (newznab.title_matches(t, m["title"], m.get("year"), alt_titles=alts, year_slack=1)
                or not YEAR.search(t) and newznab.title_matches(t, m["title"], alt_titles=alts))
    return [r for r in c.get("/api/v3/release", movieId=m["id"]) or []
            if r.get("protocol") == "usenet" and same(r.get("title") or "")]


def _pick_keep(c, m, rec, tagged=False):
    """The (at most 3) usenet releases that lose no axis of our file, and why none when it is empty: the one closest to
    ours first, then the smallest that gains something, a Remux last; for a tagged movie the most gains first. While our own release is still listed the row offloads as it is, so only a copy
    that gains something is worth a swap."""
    rels = _listed(c, m)
    own = (rec.get("name") or "").lower()
    listed = any((r.get("title") or "").lower() == own for r in rels)
    out = []
    for r in rels:
        if (r.get("title") or "").lower() == own:
            continue
        if (qual(r).get("name") or "").upper() == "BR-DISK":
            continue  # a full disc (BDMV or ISO) is no playable file to offload (12-19: Wolf Man's COMPLETE.UHD.BLURAY)
        remux = "remux" in (qual(r).get("name") or "").lower()
        if tagged and not remux:
            continue
        rel = [r["title"], qual(r).get("resolution") or 0, r.get("size") or 0]
        lost, unk, gained = pickrules.judge(rec, rel, newznab.edition_of, newznab.language_tags)
        if not lost and not unk and (gained or not listed):
            out.append((len(gained), r, remux))
    ours = rec.get("size") or 0
    out.sort(key=lambda x: (-x[0], -(x[1].get("customFormatScore") or 0), -(x[1].get("size") or 0)) if tagged else
             (x[2] and not pickrules.REMUX.search(rec.get("name") or ""), x[0] > 0,
              (x[1].get("size") or 0) if x[0] else abs((x[1].get("size") or 0) - ours)))
    why = "our release is still listed and no copy gains anything" if listed else "no usenet copy keeps every axis"
    return [r for _, r, _ in out[:3]], why


def _own_rec(m, f):
    name = f.get("sceneName") or os.path.splitext(os.path.basename(f.get("relativePath") or f["path"]))[0]
    mi = f.get("mediaInfo") or {}
    return {"title": m["title"], "name": name, "size": f["size"], "res": qual(f).get("resolution"),
            "cut": sorted(newznab.edition_of(name, m["title"])),
            "lang": sorted(newznab.language_tags(name, m["title"])),
            "ours": {k: mi.get(k) for k in ("audioCodec", "audioChannels", "audioLanguages",
                                            "videoDynamicRangeType", "videoDynamicRange")}}


def main(argv=None, env=None, radarrs=None, db=None, fetch=None, run_born=None, clock=time.monotonic) -> int:
    ap = argparse.ArgumentParser(prog="offload.born_batch", description=__doc__.split("\n")[0])
    ap.add_argument("--radarr", type=int, help="index in RADARR_URL; default every instance")
    ap.add_argument("--limit", type=int, default=1, help="stop after K movies imported (K picks in a dry run)")
    ap.add_argument("--apply", action="store_true", help="import for real; default is a dry run")
    ap.add_argument("--state", help="default: born-batch.json next to the tiering db")
    ap.add_argument("--local", action="store_true", help="also local (whole) rows, not only offloaded ones")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--tag", help="Radarr tag label: only movies carrying it, and for them the best Remux that "
                      "loses nothing, of any size; without it no Remux is fetched")
    mode.add_argument("--keep", action="store_true",
                    help="pick any usenet copy that loses nothing against our file, not only a Remux")
    ap.add_argument("--max-fails", type=int, default=3, help="stop after N consecutive failed movies")
    ap.add_argument("--max-minutes", type=float, default=50, help="stop starting movies after M minutes")
    args = ap.parse_args(sys.argv[1:] if argv is None else argv)
    e = os.environ if env is None else env
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        from . import runner, state as st
        cfg = runner.Config.from_env(env)
        if radarrs is None:
            radarrs = reg.clients_from_env(e, timeout=300)[0]
        idx = list(range(len(radarrs))) if args.radarr is None else [args.radarr]
        if not idx or any(not 0 <= i < len(radarrs) for i in idx):
            log.error("--radarr %s: %d Radarr instance(s) configured", args.radarr, len(radarrs))
            return 2
        pairs = paths.parse_path_map(e.get("TIERING_ARR_PATH_MAP") or "")
        if db is None:
            db = st.open_db(cfg.db, create=False)
        spath = args.state or os.path.join(os.path.dirname(str(cfg.db)) or ".", "born-batch.json")
        try:
            with open(spath) as f:
                state = json.load(f)
        except FileNotFoundError:
            state = {}
        if not isinstance(state, dict):
            raise ValueError("state file is not an object")
        tmpdir = os.path.join(tempfile.gettempdir(), "born-batch")
        os.makedirs(tmpdir, exist_ok=True)
    except Exception as ex:  # noqa: BLE001
        log.error("settings: %s: %s", type(ex).__name__, ex)
        return 2
    fetch = fetch or _fetch
    run_born = run_born or (lambda a: born.main(a, env=env))
    n = dict(imported=0, picked=0, refused=0, no_remux=0, no_keep=0, failed=0, skipped=0, quality=0)
    start, fails, rc = clock(), 0, 0

    def record(key, status, why, nzb=None):
        state[key] = {"status": status, "at": datetime.now(timezone.utc).isoformat(), "why": why}
        if nzb:
            state[key]["nzb"] = nzb
        _save(spath, state)

    def done():
        return n["imported"] >= args.limit if args.apply else n["picked"] >= args.limit

    stop = False
    for i in idx:
        if stop:
            break
        c = radarrs[i]
        try:
            cands = []
            tid = None
            if args.tag:
                tid = next((t.get("id") for t in c.get("/api/v3/tag") or []
                            if (t.get("label") or "").lower() == args.tag.lower()), None)
                if tid is None:
                    log.error("r%d: no Radarr tag called %r, nothing picked", i, args.tag)
                    rc = 2
                    continue
            for m in c.get("/api/v3/movie") or []:
                if tid is not None and tid not in (m.get("tags") or []):
                    continue
                f = m.get("movieFile") or {}
                if not m.get("hasFile") or not f.get("path") or (
                        not args.keep and "remux" in (qual(f).get("name") or "").lower()):
                    continue
                row = db.execute("SELECT id, state FROM files WHERE lib_path=?",
                                 (reg.map_path(f["path"], pairs),)).fetchone()
                if row and (row[1] == "offloaded" or (args.local and row[1] == "whole")):
                    cands.append((f.get("size") or 0, m, f, row[0], row[1]))
        except Exception as ex:  # noqa: BLE001
            log.error("r%d: library list failed: %s", i, type(ex).__name__)
            n["failed"] += 1
            fails += 1
            if fails >= args.max_fails:
                rc = 1
                break
            continue
        cands.sort(key=lambda x: x[0])
        for size, m, f, rowid, rstate in cands:
            if done():
                stop = True
                break
            if (clock() - start) / 60 >= args.max_minutes:
                log.info("born_batch: max-minutes reached")
                stop = True
                break
            key = f"r{i}-m{m['id']}"
            if _skip(state.get(key), args.apply, datetime.now(timezone.utc), bool(args.tag)):
                n["skipped"] += 1
                continue
            tag = f"{key} row={rowid} {rstate} {size / 1e9:.1f}GB"
            nzb = os.path.join(tmpdir, key + ".nzb")
            side = os.path.join(tmpdir, key + ".json")
            kept = False
            hard = False  # born rc 2 or 3, or an exception
            prior = state.get(key) or {}
            have = bool(args.apply) and os.path.exists(prior.get("nzb") or "") and os.path.exists(side)
            owed = have and prior.get("status") == "quality"  # imported: only the arr's quality is still to set
            try:
                f = c.get("/api/v3/moviefile/%d" % f["id"]) or f  # the movie list's copy can lack mediaInfo
                res = qual(f).get("resolution")
                need = hdr_need((f.get("mediaInfo") or {}).get("videoDynamicRangeType"))
                tag += f" {res}p hdr={','.join(sorted(need)) or '-'}"
                status, why = "no_remux", "no matching usenet Remux"
                if have and prior.get("status") in ("picked", "quality"):
                    rels = [None]  # reuse: no search
                    nzb = prior["nzb"]
                else:
                    status = "no_remux" if args.tag else "no_keep"
                    rels, why = _pick_keep(c, m, _own_rec(m, f), bool(args.tag))
                refused = False
                for r in rels:
                    if r is not None:
                        tag += f" release={(r.get('size') or 0) / 1e9:.1f}GB"
                        raw = fetch(r["downloadUrl"], r.get("guid"))
                        bad = born.reject(raw)
                        if bad:
                            why = f"rejected: {bad}"
                            continue
                        with open(nzb, "wb") as fh:
                            fh.write(raw)
                        with open(side, "w") as fh:
                            json.dump({"quality": r["quality"], "releaseGroup": r.get("releaseGroup"),
                                       "sceneName": r["title"]}, fh)
                    cmd = ["--nzb", nzb, "--movie-id", str(m["id"]), "--radarr", str(i),
                           "--release-json", side] + ([] if args.apply else ["--dry-run"])
                    small = args.apply and not owed and cfg.fully_remote
                    b = run_born(cmd + (["--quality-only"] if owed else ["--small"] if small else []))
                    if b == born.NOT_SMALL_RC:  # watched lately, or not three whole copies: today's start
                        b = run_born(cmd)
                    if b == 0:
                        status, why = ("done", "imported") if args.apply else ("picked", "dry run pick")
                        break
                    if b == born.NO_ROOM_RC:  # the next run goes on with this NZB, no second search or download of it
                        status, why, kept, stop = "picked", sub.NO_ROOM, True, True
                        break
                    if b == 3 or owed:  # imported: the next run sets the quality alone, a second import would swap the row again
                        status, why, hard, kept = "quality", "imported, quality not set", True, True
                        break
                    if b == 1:
                        status, why, refused = "refused", "born refused the import", True
                        continue
                    status, why, hard = "failed", f"born rc {b}", True
                    break
                else:
                    if refused:
                        status = "refused"
            except Exception as ex:  # noqa: BLE001  # never the message: it can hold a URL
                status, why, hard = "failed", type(ex).__name__, True
                if owed:  # still imported: "failed" would drop the files and the next run would import again
                    status, kept, nzb = "quality", True, prior["nzb"]
            if status == "picked":
                kept = True
            record(key, status, why, nzb if kept else None)
            if not kept:
                for p in (nzb, side):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            n["imported" if status == "done" else status] += 1
            log.info("%s -> %s (%s)", tag, status, why)
            fails = fails + 1 if hard else 0
            if fails >= args.max_fails:
                log.error("born_batch: %d failures in a row, stopping", fails)
                rc, stop = 1, True
            if stop:
                break
    log.info("born_batch: imported=%d picked=%d refused=%d no_remux=%d no_keep=%d failed=%d skipped=%d quality=%d",
             n["imported"], n["picked"], n["refused"], n["no_remux"], n["no_keep"], n["failed"], n["skipped"],
             n["quality"])
    return rc


if __name__ == "__main__":
    sys.exit(main())
