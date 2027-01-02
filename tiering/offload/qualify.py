"""The checks a file must pass before any local byte is deleted.

``qualify`` runs five steps in order and stops at the first failure:

1. find or reuse an NZB for the exact release, and archive it. Before AltMount sees it,
   our own checks: the size, a STAT on the primary (1% or more of the articles missing,
   twice running, strikes the upload), the indexer's password flag and a RAR peek
   (passworded: struck). A struck listing is passed over without a grab;
2. import it into AltMount, once. AltMount-only evidence is not proof the release is bad:
   a failed import of an exact upload strikes nothing (``altmount_suspect``); the runner
   records a doubt for the upload after a night that was not an AltMount incident, and a
   second night's doubt strikes it (``doubt_uploads``);
3. hash ``lib_path`` itself with a fresh full read, then read the remote copy back
   through WebDAV by range reads (as tierfs plays it) and compare every chunk with
   ``lib_path``. A stored ``sha256`` is never trusted. A chunk that differs is read
   again (``compare_remote``): a read that comes right is a fluke, not a bad copy; the
   same wrong bytes every time is ``hash_mismatch``; different wrong bytes every time
   is ``hash_unsure`` (not tonight). With the release's PAR2 index in the NZB, the one
   read of ``lib_path`` also proves the upload's bytes against it (``par2_plan``), and
   only a few sample chunks are read back through WebDAV (the playback path);
4. STAT every segment on the secondary and the primary provider: none missing
   (the primary alone when TIERING_SINGLE_PROVIDER left the secondary out);
5. restore path: another release of the same title, at least the resolution
   floor, that is a different upload (it shares no message-id with our NZB) and
   whose every segment is on Usenet (either provider), like ``nzb_path``'s.

Then, best effort and never a failure, it looks for a twin (``find_twin``): a second
upload of the same bytes for a promote to read when the first copy fails. It runs last,
so it only spends the grabs the five steps left.

The first search is reused: one search per qualify, however many steps need it.

Row fields it reads:
  lib_path (required), nzb_path, release_name, title, year, imdb_id, tvdb_id,
  season, episode, is4k.
The source resolution comes from ``is4k`` or the release or file name. A 4K
source tries 4K alternatives first; 1080p is the last resort, never lower. When it
cannot be told, the floor is 1080p.

It does not write to the database. ``QualifyResult.fields`` holds only ``files``
columns for the caller to store: nzb_path, nzb_path2 (the archived NZB of the verified
restore candidate; always present, None when there is none, so a stale one is cleared),
twin_nzb_path and twin_remote_path (the same: always present, None without a twin),
remote_path, sha256, restore_score, restore_note, last_check_ts and last_stat_ok_ts. The result of each step is in
``QualifyResult.steps``, which is not a column.
"""
from __future__ import annotations

import base64
import hashlib
from contextlib import nullcontext
from dataclasses import replace
import io
import json
import logging
import os
import random
import re
import tempfile
import threading
import time
import zlib
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import xml.etree.ElementTree as ET
from xml.etree.ElementTree import ParseError

from .altmount import AltMountAuthError, AltMountError, ImportFailed, ImportTimeout
from .newznab import (BadRelease, GrabBudgetSpent, NzbTaken, NzbWait, IndexerDropped, IndexersUnavailable, RateLimited, ItemFailed, NewznabError, NotNzb, Release, SearchResult, archive_nzb, nzb_segment_ids, parse_resolution,
                      read_archived, title_matches, edition_of, english_kept, language_tags)
from .newznab import (_after_title, _clean as _nz_clean, _DATE, fold, base_title, episode_nzb, episode_span,
                      pack_matches)
from .nntp_stat import ROUND_LIMIT, SOFT as _SOFT, NntpUnavailable, ProviderCfg, iter_nzb_ids, round_limit
from .state import twin_fields, twins
from .usenet_read import CannotTell, UsenetFile, nzb_gap, spot_check
from . import par2 as par2_mod
from . import pacing
from . import paths
from . import probe as probe_mod
from . import rar_peek
from . import torrent

_ERRORS = (AltMountError, NewznabError, NntpUnavailable, OSError, ParseError,
           EOFError, zlib.error, ValueError)
MAX_GRABS = 4  # NZBs one qualify fetches (the ones our own checks strike, and the one imported)
MISSING_STRIKE_FRACTION = 0.01  # an NZB is gone when this share of its articles is missing (twice)
MAX_FAILED_GRABS = 3  # failed NZB grabs for one row before it is called unsure
GRAB_FAILED_NIGHTS = 3  # nights in a row a row's own grabs fail before it is called a miss
_READ = 1 << 20
NZB_WAITS = "not checked: this NZB is asked for again a day after it did not arrive"
TWIN_GRABS = 3  # NZB grabs one qualify may spend looking for a twin
TWIN_SAMPLES = 5  # places (1 MiB each) a twin's bytes are compared with the local file
HASH_CHUNK = 16 << 20  # bytes per range read when the remote copy is compared with L
HASH_REREADS = 2  # fresh reads of a chunk that differs, before the difference counts
HASH_REREAD_PAUSE = 2.0  # seconds before a reread (times its number)
PAR2_SAMPLES = 8  # chunks besides the first and the last that are read back when the PAR2 proves the bytes
PAR2_SAMPLE_CHUNK = 1 << 20  # bytes per read-back sample: the PAR2 already proves the bytes, so each sample
# only checks AltMount serves them; 1 MiB spans an article or two instead of 16 MiB of download
STAT_ROUND_S = 1200.0  # one STAT round (all segments of an NZB) ends as "busy" after this, or after articles / STAT_RATE
RESTORE_WAIT_S = 600.0  # the restore search that ran beside the read may take this long after the read and hash, or articles / STAT_RATE
# a round must keep this many articles a second or it is cut: the slowest hour measured on 12-31 ran 181 a second (243, 568 and
# 1188 in the others), so 25 is a provider that is really stuck; 115,000 articles (~80 GB) get 4600 s instead of 1200
STAT_RATE = 25.0
RESTORE_REUSE_S = 6 * 3600.0  # a kept "every article there" mark of a restore candidate counts this long: nothing asks again after the row passes on it
CUT_NIGHTS = 3  # a row cut this many times in a row is named in the log
HASH_WORKERS = 4  # range reads in flight during the compare
# Waits before each late read of a chunk AltMount serves wrong while the upload is L (17.5
# min in all). Seen live: a segment AltMount had restarted mid-read was served with its own
# head repeated for over 10 minutes, to every reader, then right again.
HASH_FAULT_PAUSES = (30.0, 120.0, 300.0, 600.0)
HASH_FAULT_MAX = 2  # chunks one compare waits out like that; more is a read fault at once
# A listing (or NZB file) is only "the same file" when its size is near the local file's.
# NZB sizes count par2 and yEnc overhead, so they run a little above the file: allow from
# SIZE_RATIO_MIN to SIZE_RATIO_MAX times the local size. A same-titled release of another
# edition (a much larger or smaller encode) falls outside and is skipped.
SIZE_RATIO_MIN = 0.98
SIZE_RATIO_MAX = 1.25
# Loose candidates: when no listing carries the local release's name (an obfuscated upload,
# a renamed re-post), a few listings of about the right size are tried anyway. The name was
# only ever a filter; the byte-for-byte compare after import is the proof, so a wrong guess
# costs one grab, one import and (another size) one HEAD. The best LOOSE_POOL listings by
# rank are all a row ever tries (struck ones included, so a row with many same-size uploads
# does not grab a new guess every night); struck ones are skipped, and of the rest at most
# LOOSE_GRABS are tried in one qualify. A guess shown not to be L (another size, other bytes)
# is struck for LOOSE_REFUTED_TTL_S, one AltMount cannot import for BAD_TTL_S. With every one
# struck the row is a plain no_exact_nzb again, which the runner searches again in a week; so
# is the qualify that refutes the last one (``refuted``), and one whose guesses were not grabbed.
LOOSE_GRABS = 2
LOOSE_POOL = 4
PACK_GRABS = 2  # season pack NZBs one qualify may grab looking for the row's episode
LOOSE_REFUTED_TTL_S = 30 * 86400.0  # its NZB does not change: it would fail the same way
LOOSE_RATIO_MIN = 0.99
LOOSE_RATIO_MAX = 1.15
LOOSE_NAMELESS_MAX = 1.12  # a listing for a movie whose name has no release group (_find_loose, last tier): 1.00 to this times ours
LOOSE_NAMELESS_POOL = 2  # ...and only the best two are ever tried per row: a refuted one is struck for LOOSE_REFUTED_TTL_S, so 2 NZBs in 30 days
LOOSE_RATIO_TYPICAL = 1.03  # yEnc plus a little par2: listings nearest this rank first
HOLE_MIN = 4096  # zeroed bytes in L, where the upload holds data, that make L the damaged side
_ZEROS = b"\0" * (64 << 10)  # a run this long in the remote chunk, not in L: zero-filled


class Stopping(Exception):
    """The runner is stopping: a long local or remote read ends at its next chunk; the qualify is deferred."""


@dataclass
class QualifyResult:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    fields: dict = field(default_factory=dict)  # files columns only
    steps: dict = field(default_factory=dict)   # per-step detail, for logs
    read_bytes: int = 0  # whole-file remote read this qualify started (the file's size), whatever the verdict
    back_in: float | None = None  # seconds until every dropped indexer answers again; None: none is dropped
    budget_only: bool = False  # background work whose only trouble was a spent search or grab budget


def resolution_floor(src_res: int) -> int:
    """Lowest resolution an alternative may have, given the source's.

    Never below 1080p for a 1080p or 4K source: a 4K source may fall back to 1080p, but
    only as the last resort (``score_restore`` tries every 4K alternative first). A source
    below 1080p gets a 720p floor. An unknown source (0) gets 1080p.
    """
    return 720 if 0 < src_res < 1080 else 1080


SRC_PROBE_LEN = 8 * 1024 * 1024  # = substitute.PROBE_LEN: the head probed for the picture class


PROBE_RETRY_S = 600.0  # a probe that could not run (a busy share, a timeout) is tried again after this long
_probe_failed: dict = {}  # (path, size, mtime_ns) -> time.monotonic() of such a probe


@lru_cache(maxsize=4096)
def _probe_res(path: str, size: int, mtime_ns: int) -> int:
    """Raises when the head could not be read or probed: that is no answer, and lru_cache keeps none."""
    with open(path, "rb") as f:
        return int(probe_mod.probe_bytes(f.read(SRC_PROBE_LEN)).get("res") or 0)


def source_resolution(row: dict) -> int:
    """The source's resolution, from ``is4k``, the name, else its file's head probed; 0 when unknown."""
    if row.get("is4k"):
        return 2160
    for k in ("release_name", "lib_path"):
        if row.get(k):
            r = parse_resolution(os.path.basename(str(row[k])))
            if r:
                return r
    lp = row.get("lib_path")
    if lp:
        try:
            st = os.stat(lp)
        except OSError:
            return 0
        key = (str(lp), st.st_size, st.st_mtime_ns)
        if time.monotonic() - _probe_failed.get(key, -PROBE_RETRY_S) < PROBE_RETRY_S:
            return 0
        try:
            return _probe_res(*key)
        except Exception:  # unknown for now, not for the life of the process: an SD file would keep a 1080p floor
            _probe_failed[key] = time.monotonic()
    return 0


def release_name_of(row: dict) -> str:
    if row.get("release_name"):
        return str(row["release_name"])
    p = os.path.basename(str(row.get("lib_path") or ""))
    return os.path.splitext(p)[0]


_SPLIT = re.compile(
    r"[ ._\-(\[]((?:19|20)\d{2}|s\d{1,2}e\d{1,3}|\d{1,2}x\d{2,3})(?:[ ._\-)\]]|$)", re.I)


# HEVC when nothing noticeable is lost (Penn, 12-11). A listing's picture is judged by its size
# in H.264 terms (HEVC and AV1 need about half the bits, so their size counts double): under
# PICTURE_MIN_FRAC of ours is a noticeably smaller picture. A live substitute drops such a
# listing unread; within one resolution an HEVC listing that keeps the picture, and whose name
# agrees with ours on HDR, is tried first. Sound, subtitles and the HDR the file really has are
# proved by the probe afterwards, for every listing alike.
_HEVC = re.compile(r"(?i)(?<![a-z0-9])(?:x\.?265|h\.?265|hevc)(?![a-z0-9])")
_AV1 = re.compile(r"(?i)(?<![a-z0-9])av1(?![a-z0-9])")
_HDR = re.compile(r"(?i)(?<![a-z0-9])(?:hdr10\+?|hdr|dv|dovi|dolby[ .-]?vision)(?![a-z0-9])")
# a 4K disc release is HDR unless its name says SDR (4421: Beverly Hills Cop II, a PQ picture its name does not mention)
from .pickrules import REMUX  # noqa: E402  # (pickrules imports this module only inside its functions)
_UHD_DISC = re.compile(r"(?i)^(?!.*(?<![a-z0-9])sdr(?![a-z0-9]))(?=.*(?<![a-z0-9])2160p(?![a-z0-9])).*(?<![a-z0-9])uhd[ ._-]?blu-?ray(?![a-z0-9])")
PICTURE_MIN_FRAC = 0.8
# names of video Quick Sync cannot decode (MPEG-4 ASP, VC-1, H.264 10-bit); MPEG-2 decodes
_NO_GPU_DEC = re.compile(r"(?i)(?<![a-z0-9])(?:xvid|divx|vc-?1|wmv\d*|hi10p?)(?![a-z0-9])")
_TEN_BIT = re.compile(r"(?i)(?<![a-z0-9])10[ .-]?bit(?![a-z0-9])")


def gpu_undecodable(title: str) -> bool:
    """True when the name says video Quick Sync cannot decode, so no rebuild could read it with CPU video work off.
    shortcut: 10bit counts only when no HEVC/AV1 tag shows (those decode 10-bit), upgrade if a name hides its codec"""
    from .stitch import cpu_encode
    if cpu_encode():
        return False
    return bool(_NO_GPU_DEC.search(title) or (_TEN_BIT.search(title) and not (_HEVC.search(title) or _AV1.search(title))))


def _avc_equiv(name: str) -> float:
    return 2.0 if _HEVC.search(name) or _AV1.search(name) else 1.0


def picture_kept(rel, row: dict) -> bool | None:
    """True when the listing's size says the same picture as ours or better, False when a
    noticeably smaller one, None when either size is unknown."""
    local, size = row.get("size"), getattr(rel, "size", 0)
    if not local or not size:
        return None
    mine = int(local) * _avc_equiv(release_name_of(row))
    return int(size) * _avc_equiv(getattr(rel, "title", "") or "") >= mine * PICTURE_MIN_FRAC


def prefer_hevc(rel, row: dict) -> bool:
    """True when `rel` is an HEVC listing that is tried before the others of its resolution."""
    title = getattr(rel, "title", "") or ""
    if not _HEVC.search(title):
        return False
    if bool(_HDR.search(release_name_of(row))) != bool(_HDR.search(title)):
        return False  # HDR against SDR by the names: another picture, never preferred
    return picture_kept(rel, row) is True


def _alt_titles(v) -> list:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            v = [v] if v.strip() else []
    return [t for t in (v or []) if isinstance(t, str) and t.strip()]


def identity(row: dict) -> dict:
    """Title, year, season and episode, from the row or parsed from the name.

    Also what a search and a title match need for a series the season and episode number
    do not tell: ``alt_titles`` (the arr's alternate titles, a list or its JSON), ``air_date``
    for a daily show and ``absolute`` for an anime (from the row, or the release name when the
    row's ``series_type`` is daily or anime), ``alt_numbers``: the season and episode the
    file's own release name says, when the arr numbers it differently now (a TVDB renumber),
    and ``span``: how many episodes after the first the file holds, by its release name (1 for
    "S01E01-E02"; the register lists such a file under its first episode)."""
    name = release_name_of(row)
    title, year = row.get("title"), row.get("year")
    season, episode = row.get("season"), row.get("episode")
    if not title:
        m = _SPLIT.search(" " + name)
        raw = (" " + name)[: m.start()] if m else name
        title = raw.replace(".", " ").replace("_", " ").strip()
        if m and not year and re.fullmatch(r"(?:19|20)\d{2}", m.group(1)):
            year = int(m.group(1))
    named = re.search(r"s(\d{1,2})e(\d{1,3})", name, re.I)
    if season is None or episode is None:
        if named:
            season, episode = int(named.group(1)), int(named.group(2))
    alt_numbers = []
    if named and season is not None and episode is not None \
            and (int(named.group(1)), int(named.group(2))) != (_num(season), _num(episode)):
        alt_numbers.append((int(named.group(1)), int(named.group(2))))
    stype = str(row.get("series_type") or "").lower()
    episodic = row.get("kind") == "episode" or stype in ("daily", "anime")
    air_date, absolute = row.get("air_date"), _num(row.get("absolute"))
    if stype != "anime":
        absolute = None  # only an anime is told by its absolute number: "1x05" is not E01
    if stype not in ("daily", "") and (season is not None and episode is not None):
        air_date = None
    if air_date:
        air_date = str(air_date)[:10]
    elif episodic and (stype == "daily" or not named):
        # a daily show's file is named by its date, not by season and episode
        dm = _DATE.search(name)
        if dm:
            air_date = f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
            stype = stype or "daily"
    if absolute is None and episodic and stype == "anime" and not air_date:
        am = re.search(r"[ ._]-[ ._]0*(\d{1,4})(?:v\d)?(?:[ ._\[(-]|$)", name)
        if am:
            absolute = int(am.group(1))
            stype = stype or "anime"
    # read at the name's own numbers: "S01E01-E02", or an anime's "Title - 05-06"
    own_abs = re.search(r"[ ._]-[ ._]0*(\d{1,4})(?:v\d)?(?:[ ._\[(~-]|$)", name) if stype == "anime" else None
    span = episode_span(name, int(named.group(1)) if named else None, int(named.group(2)) if named else None,
                        absolute=int(own_abs.group(1)) if own_abs else None)
    return {"title": title, "year": year or None, "season": season, "episode": episode,
            "imdb_id": row.get("imdb_id"), "tvdb_id": row.get("tvdb_id"),
            "alt_titles": _alt_titles(row.get("alt_titles")), "series_type": stype,
            "air_date": air_date, "absolute": absolute, "alt_numbers": alt_numbers, "span": span}


def _clean(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", fold(s)).split())


# A movie's listings carry the year of its festival or home release as often as the one the
# arr has (Terrifier: 2016 in every name, 2018 in Radarr; Woman of the Hour 2023/2024). A
# listing the indexer tagged with this movie's own imdb id may be this many years off.
ID_YEAR_SLACK = 2


def _matches(rel_title: str, ident: dict, strict: bool = False, imdb: int | None = None) -> bool:
    """Is a listing a release of this row's series and episode (``title_matches``, with the
    row's alternate titles, air date, absolute number, earlier numbering and the episodes a
    multi-episode file holds). ``strict`` for a listing no id filtered (``Release.no_id``);
    ``imdb`` the listing's own imdb attribute (``Release.imdb``): when it is the row's, the
    year may be ``ID_YEAR_SLACK`` off."""
    own = str(ident.get("imdb_id") or "").lower().removeprefix("tt").lstrip("0")
    slack = ID_YEAR_SLACK if imdb and own and str(imdb) == own and not strict else 0
    return title_matches(rel_title, ident["title"] or "", ident["year"], ident["season"],
                         ident["episode"], alt_titles=ident.get("alt_titles") or (),
                         air_date=ident.get("air_date"), absolute=ident.get("absolute"),
                         alt_numbers=ident.get("alt_numbers") or (), span=ident.get("span") or 0,
                         strict=strict, year_slack=slack)


def _enough_for(row: dict, ident: dict, indexers=None):
    """When the primary indexer's answer settles a search of ``row``: it lists the row's own release
    by name and a candidate of the quality floor or better under another name (what the exact-NZB
    and restore steps read). A listing of the own name alone may be our own upload, which restore
    excludes, so then the backup indexers are asked too. With ``indexers`` (qualify's own search, which
    the exact-NZB step reads) the own-name listing must be one that step can take (``_takeable``)."""
    name, floor = release_name_of(row), resolution_floor(source_resolution(row))

    def named(r) -> bool:
        return _same_name(r.title, name) if indexers is None else _takeable(indexers, r, name, int(row.get("size") or 0))

    def enough(rels) -> bool:
        ok = [r for r in rels if _matches(r.title, ident, getattr(r, "no_id", False), getattr(r, "imdb", None))
              and not getattr(r, "fallback", False)]
        return (any(named(r) for r in ok)
                and any(r.resolution >= floor and not _same_name(r.title, name) for r in ok))
    return enough


SEASON_WAITING = 6  # waiting episodes of one season from which one season search serves them all


def _search(indexers, ident: dict, enough=None, fresh: bool = False, season_wait: int = 0):
    kw = {"fresh": True} if fresh else {}
    if season_wait >= SEASON_WAITING and not fresh:
        kw["by_season"] = season_wait
    daily = ident.get("series_type") == "daily" or (
        ident.get("air_date") and ident["season"] is None and ident["episode"] is None)
    if daily and ident.get("air_date"):
        kw["air_date"] = ident["air_date"]
    if ident.get("absolute") is not None and ident.get("series_type") == "anime":
        kw["absolute"] = ident["absolute"]  # asked when the episode search finds nothing
    return indexers.search(title=base_title(ident["title"] or ""), imdb_id=ident["imdb_id"],
                           tvdb_id=ident["tvdb_id"], season=ident["season"],
                           episode=ident["episode"], enough=enough, **kw)


def _search_packs(indexers, ident: dict, fresh: bool = False):
    """Season pack listings of the row's season (a search by season alone). The primary's answer
    settles it when it lists a pack of this show and season."""
    def enough(rels) -> bool:
        return any(pack_matches(r.title, ident["title"] or "", ident["season"],
                                ident.get("alt_titles") or (), strict=getattr(r, "no_id", False))
                   for r in rels)
    return indexers.search(title=base_title(ident["title"] or ""), imdb_id=ident["imdb_id"],
                           tvdb_id=ident["tvdb_id"], season=ident["season"], enough=enough,
                           **({"fresh": True} if fresh else {}))


def _newer(now, found) -> SearchResult:
    """What ``now`` lists and the saved ``found`` did not; as complete as ``now``."""
    new = SearchResult(r for r in now if r not in found)
    new.failed, new.total = now.failed, now.total
    return new


def stat_status(path: str, providers, dead: dict | None = None) -> str:
    """STAT an NZB file on each provider. ``ok``, ``missing`` or ``unchecked``.

    ``providers`` is a list of (label, checker). A provider that cannot be asked makes
    the answer ``unchecked`` (never ``missing``); with ``dead`` given, one that refused
    the login or reported a quota is remembered there and not asked again. An NZB that
    is not valid, has no segment or lacks any segment is ``missing``; any other error
    reading it (a disk fault, say) is ``unchecked``.
    """
    dead = {} if dead is None else dead
    for label, fn in providers:
        if label in dead:
            return "unchecked"
        try:
            out = fn(path)
        except NntpUnavailable as e:
            if e.kind in _SOFT:
                dead[label] = e.kind
            return "unchecked"
        except (ParseError, EOFError, zlib.error):  # not an NZB at all: as good as a dead one
            return "missing"
        except Exception:  # noqa: BLE001  # a read error says nothing about the articles
            return "unchecked"
        if out["total"] == 0 or out["missing"]:
            return "missing"
    return "ok"


def stat_detail(path: str, providers, dead: dict | None = None) -> dict:
    """``stat_status`` per provider, with what each one lacks: {label: {"status": "ok" | "missing" |
    "unchecked", "missing_ids": [...] | None, "missing": n}}. ``missing_ids`` is the provider's own list,
    capped by the checker (``missing`` is the full count, so a caller can tell a capped list); it is None
    when the provider was not asked or the NZB on disk is not one (it does not parse, or has no segment):
    then ``nzb_bad`` is True, which says nothing about the provider. Every provider is asked: one lacking
    an article is not the end of the question."""
    dead = {} if dead is None else dead
    out: dict = {}
    bad = False  # the NZB on disk is not one: the next provider is not asked to read it again
    for label, fn in providers:
        if bad:
            out[label] = {"status": "missing", "missing_ids": None, "nzb_bad": True}
            continue
        if label in dead:
            out[label] = {"status": "unchecked", "missing_ids": None}
            continue
        try:
            r = fn(path)
        except NntpUnavailable as e:
            if e.kind in _SOFT:
                dead[label] = e.kind
            out[label] = {"status": "unchecked", "missing_ids": None}
            continue
        except (ParseError, EOFError, zlib.error):
            out[label] = {"status": "missing", "missing_ids": None, "nzb_bad": True}
            bad = True
            continue
        except Exception:  # noqa: BLE001
            out[label] = {"status": "unchecked", "missing_ids": None}
            continue
        if r["total"] == 0:
            out[label] = {"status": "missing", "missing_ids": None, "nzb_bad": True}
            bad = True
        elif r["missing"]:
            out[label] = {"status": "missing", "missing_ids": list(r.get("missing_ids") or []),
                          "missing": int(r["missing"])}
        else:
            out[label] = {"status": "ok", "missing_ids": [], "missing": 0}
    _confirm_sole(providers, out)
    return out


def _confirm_sole(providers, out) -> None:
    """An article that only one provider says it has is read by BODY from it (`Checker.confirm`: a STAT "have it" proves
    nothing); one that does not come is added to that provider's lacking list, so no caller counts it as found. More than a
    few such articles: that provider is "unchecked", the file is judged later."""
    asked = [(lb, fn) for lb, fn in providers if out.get(lb, {}).get("status") in ("ok", "missing") and hasattr(fn, "confirm")
             and out[lb].get("missing_ids") is not None and out[lb].get("missing", 0) <= len(out[lb]["missing_ids"])]
    if len(asked) != len(providers) or len(asked) < 2:
        return
    lacks = {lb: set(out[lb]["missing_ids"]) for lb, _ in asked}
    for lb, fn in asked:
        sole = [m for m in set().union(*lacks.values()) if m not in lacks[lb] and all(m in lacks[o] for o, _ in asked if o != lb)]
        if not sole:
            continue
        try:
            gone = fn.confirm(fn.pools[0], sole)
        except NntpUnavailable:
            out[lb] = {"status": "unchecked", "missing_ids": None}
            continue
        if gone:
            out[lb] = {"status": "missing", "missing_ids": list(out[lb]["missing_ids"]) + gone,
                       "missing": int(out[lb].get("missing", 0)) + len(gone)}


def stat_ids(ids, providers) -> dict:
    """STAT these message-ids once more on every provider: {label: {"status", "missing_ids"}} like
    ``stat_detail``. A provider that cannot check ids, fails, or answers for another count is
    ``unchecked``."""
    ids = list(ids)
    out: dict = {}
    for label, fn in providers:
        chk = getattr(fn, "check_ids", None)
        if chk is None:
            out[label] = {"status": "unchecked", "missing_ids": None}
            continue
        try:
            r = chk(ids)
        except Exception:  # noqa: BLE001
            out[label] = {"status": "unchecked", "missing_ids": None}
            continue
        if r.get("total") != len(ids):
            out[label] = {"status": "unchecked", "missing_ids": None}
        else:
            out[label] = {"status": "missing" if r.get("missing") else "ok",
                          "missing_ids": list(r.get("missing_ids") or [])}
    return out


def stat_nzb_bytes(raw: bytes, providers, tmp_dir: str, dead: dict | None = None) -> str:
    """``stat_status`` for NZB bytes not archived (yet): through a temp file that is removed."""
    os.makedirs(tmp_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=tmp_dir, prefix=".stat-", suffix=".nzb")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        return stat_status(tmp, providers, dead)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


LIVE_STAT_SAMPLE = 2000  # articles a live pick STATs of a candidate, spread over the whole file


def stat_sample(raw: bytes, providers, tmp_dir: str, dead: dict | None = None,
                n: int = LIVE_STAT_SAMPLE) -> str:
    """``stat_status`` on n of the NZB's articles taken at random, for a live pick: every article
    of a 70 GB file takes minutes per provider, and a viewer waits. A loss spread over the file
    shows in the sample; a short run of lost articles may not, and then the rebuild's read of it
    fails as any other read would. ``providers`` are ``nntp_stat.Checker``s (``check_ids``).
    ``dead`` is not used: the caller keeps one for a whole promote, and a provider that refused one
    login (a full connection table answers like a bad password) is asked again soon (``DOWN_S``)."""
    tmp = None
    try:  # the temp file is made in here too: a full or read-only disk is "unchecked", not an error
        os.makedirs(tmp_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=tmp_dir, prefix=".stat-", suffix=".nzb")
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        ids = list(iter_nzb_ids(tmp))
    except (ParseError, EOFError, zlib.error):  # not an NZB at all: as good as a dead one
        return "missing"
    except Exception:  # noqa: BLE001  # a disk fault says nothing about the articles
        return "unchecked"
    finally:
        try:
            if tmp:
                os.unlink(tmp)
        except OSError:
            pass
    if not ids:
        return "missing"
    # n ids evenly spaced over the whole list from a random start, the last articles included: any
    # run of len/n (rounded up) or more lost articles is always hit
    off = random.randrange(len(ids))
    pick = ids if len(ids) <= n else [ids[(i * len(ids) + off) // n] for i in range(n)]
    for label, fn in providers:
        try:
            out = fn.check_ids(pick)
        except Exception:  # noqa: BLE001  # it cannot be asked now, or any other fault: not asked
            return "unchecked"
        if out["total"] == 0 or out["missing"]:
            return "missing"
    return "ok"


def present(providers) -> tuple:
    """The providers that are set up. With TIERING_SINGLE_PROVIDER the secondary is None
    and every check runs on the primary alone."""
    return tuple((label, fn) for label, fn in providers if fn is not None)


def _stat_ok(raw: bytes, providers, tmp_dir: str, dead: dict):
    """True when every article is on every provider, False when one is missing, None
    when a provider could not be asked."""
    r = stat_nzb_bytes(raw, providers, tmp_dir, dead)
    return True if r == "ok" else (False if r == "missing" else None)


MAX_REJECTED = 40  # how many dropped candidates a result names (the counts hold all of them)


@dataclass
class Fit:
    """The stricter rules of a live substitute (`substitute.py`): the pick must be the same cut
    with the same sound, because a viewer is moved onto it without being asked. With a `Fit`,
    `score_restore` also drops a candidate whose name says another cut (`edition_of`) or other
    language words (`language_tags`) than ours, and tries the candidates nearest to the
    source's resolution first: the same, then the next higher, then the next lower.
    `accept(rel, raw)` is asked last, for a candidate whose articles are all there: None takes
    it, a string says why not (the substitute probes the file's run time and sound there). Each
    refusal costs an import, so after `max_refused` of them no more are tried."""
    accept: object = None
    max_refused: int = 3
    same_res: bool = True  # a candidate whose name gives another resolution than the source's is dropped unread
    donor: bool = False  # a live rebuild's source, scaled into our picture: every class from 720p up, nearest first
    hdr: bool | None = None  # our picture is HDR, as the probe read it; None: go by the names
    kept_first: bool = False  # of releases that fit equally well those whose NZB is here already: they cost no download


def name_tags(row: dict, tags) -> frozenset:
    """`tags` (edition_of or language_tags) of what the row's file is called: its release name
    and its library name together."""
    title = row.get("title")
    out = set()
    for k in ("release_name", "lib_path"):
        if row.get(k):
            out |= tags(os.path.splitext(os.path.basename(str(row[k])))[0], title)
    return frozenset(out)


def _nearest_first(src: int):
    """Sort key part: the source's resolution first, then higher ones from the nearest up,
    then lower ones from the nearest down. An unknown source keeps highest first."""
    def key(res: int):
        if not src:
            return (0, -res)
        if res == src:
            return (0, 0)
        return (1, res - src) if res > src else (2, src - res)
    return key


# source, service and sound tokens of a release name (words of _clean): releases of one disc or one service usually
# carry the same untouched audio, which the rebuild copies and proves by unit hashes (rung 1)
_AUDIO_TAGS = re.compile(r"\b(?:atmos|truehd|dts hd(?: ma| hra)?|dts x|dtshd|dtsx|ddp?\d|remux|bluray|web ?dl|webrip|"
                         r"amzn|nf|dsnp|atvp|hmax|max|pcok|hulu|imax)\b")


def audio_alike(title: str, own: str) -> int:
    """How many source, service and sound tokens two release names share."""
    tags = lambda n: set(_AUDIO_TAGS.findall(_clean(n or "")))  # noqa: E731
    return len(tags(title) & tags(own))


def size_limit(row: dict) -> int | None:
    """Up to here a replacement is about as big as ours: ours + 5 GB; None when ours is unknown. For a movie only the
    order uses it (Penn 01-01: upgrade, don't downgrade); an episode over it is refused while our file plays."""
    return int(row["size"]) + 5_000_000_000 if row.get("size") else None


def size_tier(rel, row: dict, limit: int | None, pack: bool = False) -> tuple:
    """Sort key part: 0 at or under the limit with the picture kept (an unknown size counts as under). Then for a movie:
    1 over it, the smallest first, 2 a remux when ours is none (Penn wants those by tag), 3 a noticeably smaller picture;
    for an episode the smaller picture, then over the limit. A season pack's size is not a file's."""
    n = getattr(rel, "size", 0)
    over, less = bool(limit and n > limit), picture_kept(rel, row) is False
    if pack:
        return (0, 0)
    if row.get("kind") == "episode":
        return (2, n) if over else (int(less), 0)
    if REMUX.search(getattr(rel, "title", "") or "") and not REMUX.search(release_name_of(row)):
        return (2, n)
    return (3, 0) if less else (1, n) if over else (0, 0)


def score_restore(row: dict, indexers, own_ids: frozenset | None,
                  stop_at: int | None = None, found=None, verify=None,
                  fit: Fit | None = None, packs=None, max_gone: int | None = None) -> dict:
    """Count releases that could replace this file if the exact upload dies.

    ``own_ids`` is the set of message-ids of our NZB. A candidate whose NZB shares
    any message-id with it is the same upload, whatever it is called, and does not
    count. Size never decides. Two candidates that share message-ids count once.

    ``found`` is a search result the caller already has (else it searches once).
    ``verify(raw)`` is called with a disjoint candidate's NZB bytes and says whether its
    articles are all there: True counts it, False drops it (``dead`` counts these), None
    means it could not be checked (unsure; no more candidates are tried).

    Each candidate that passes the title and floor checks costs one NZB grab
    (cached per client). ``stop_at`` ends the loop once that many are verified, so
    a caller that only needs "is there one" pays for as few grabs as it can. An alternative
    with no NZB behind its listing, or known to have none, counts as dead (a "no"). After
    ``MAX_FAILED_GRABS`` failed grabs the row is unsure and no more are tried; a
    spent grab budget, an indexer that cannot be asked or a failed transport also make it
    unsure. None of these is a "no".

    ``packs`` (season pack listings of the row's season, from ``_search_packs``) are
    candidates too: the episode is cut out of the pack's NZB (``episode_nzb``) and that
    counts, so a show kept as season packs has a restore path.

    ``fit`` adds the live substitute's rules (see `Fit`); without it nothing here changes.

    ``max_gone`` ends the loop once that many candidates' articles were gone (each cost a grab).

    Returns {count, floor, best, downgrade, below_floor, dead, partial, unsure, note,
    candidate, rejected, why}. ``downgrade`` is True when the best verified alternative is
    below the source's resolution (a 4K source with only 1080p left).
    ``candidate`` is {title, nzb, resolution} of the first verified alternative (its NZB
    bytes), or None. ``why`` counts every dropped candidate by reason and ``rejected`` names
    the first ``MAX_REJECTED`` of them as {title, why} (other titles are counted, not named).
    ``partial`` means some indexer did not answer; ``unsure`` means ``partial`` or
    some candidate's NZB could not be checked, or ``own_ids`` was not given.
    With ``unsure``, a count of 0 means "not checked", not "no restore path".
    Raises NewznabError when no indexer answered at all.
    """
    ident = identity(row)
    floor = resolution_floor(source_resolution(row))
    if fit and fit.donor:
        floor = min(floor, 720)  # the lower classes come last (_nearest_first); below 720p is an SD upscale
    if found is None:
        found = _search(indexers, ident, _enough_for(row, ident), season_wait=int(row.get("season_wait") or 0))
    partial = bool(getattr(found, "partial", False))
    unsure = partial or own_ids is None
    own_name = _clean(release_name_of(row))
    why: dict = {}
    rejected: list = []

    def drop(rel, reason, named=True):
        why[reason] = why.get(reason, 0) + 1
        if named and len(rejected) < MAX_REJECTED:
            rejected.append({"title": rel.title, "why": reason})

    src_res = source_resolution(row)
    own_cut = name_tags(row, edition_of) if fit else frozenset()
    own_lang = name_tags(row, language_tags) if fit else frozenset()
    cands, below, unfit = [], 0, 0
    pack_ids: set = set()
    for rel in [*found, *(packs or ())]:
        is_pack = False
        no_id = getattr(rel, "no_id", False)
        if not _matches(rel.title, ident, no_id, getattr(rel, "imdb", None)):
            if packs is not None and ident["season"] is not None and pack_matches(
                    rel.title, ident["title"] or "", ident["season"], ident.get("alt_titles") or (),
                    strict=no_id):
                is_pack = True  # a season pack: its episode is cut out of the NZB below
                if not _same_show(rel, ident, as_pack=True):
                    drop(rel, "another show")
                    continue
            else:
                drop(rel, "another title", named=False)
                continue
        if getattr(rel, "fallback", False):
            drop(rel, "found by a title search only")  # maybe a same-named show
            continue
        if getattr(rel, "passworded", False):
            drop(rel, "passworded", named=False)
            if len(rejected) < MAX_REJECTED:
                rejected.append({"why": "passworded"})  # no title
            continue
        if not _same_show(rel, ident, as_pack=is_pack):
            drop(rel, "another show by its year or the indexer's attributes")
            continue
        if rel.resolution < floor:
            below += 1
            drop(rel, "below the quality floor")
            continue
        if fit and edition_of(rel.title, ident["title"]) != own_cut:
            unfit += 1
            drop(rel, "another cut by its name")
            continue
        if fit and fit.same_res and not fit.donor and src_res and rel.resolution and rel.resolution != src_res:
            unfit += 1
            drop(rel, "another resolution by its name")
            continue
        if fit and fit.donor and gpu_undecodable(rel.title):
            unfit += 1
            drop(rel, "video the GPU cannot decode by its name (CPU video work is off)")
            continue
        if fit and not english_kept(rel.title, ident["title"], own_lang):
            unfit += 1
            drop(rel, "no English sound or burned-in subtitles by its name")
            continue
        if fit and not fit.donor and src_res and rel.resolution == src_res and picture_kept(rel, row) is False:
            unfit += 1
            drop(rel, "a noticeably smaller picture than ours by its size")
            continue
        cands.append(rel)
        if is_pack:
            pack_ids.add(rel.link or rel.guid)
    # the source's resolution first, then the nearest higher, then the nearest lower: never a
    # downgrade while another option is left (a 4K source tries every 4K alternative before
    # 1080p), and a 1080p source keeps a 1080p restore path before a 4K one. That one is what a
    # live rebuild can cut into the file a viewer plays (the same picture size), and a whole-file
    # swap to it keeps Plex's transcodes and the data read per play as they were. Within a
    # resolution an HEVC listing that loses nothing by its name and size first (prefer_hevc),
    # then a name that differs from ours is the better bet for a different upload; the name never
    # decides, only the message-ids do. An unknown source resolution keeps highest first.
    near = _nearest_first(source_resolution(row))
    limit = size_limit(row)
    own_hdr = fit.hdr if fit and fit.hdr is not None else bool(_HDR.search(release_name_of(row)))

    def other_hdr(r):  # by its name HDR against our SDR or the other way round: another picture
        return bool(_HDR.search(r.title) or _UHD_DISC.search(r.title)) != own_hdr
    # a live rebuild takes that before the resolution: an SDR release never fits an HDR file (each refusal costs
    # an import), and an HDR one tone mapped into an SDR file scored SSIM 0.82 (job 4359)
    cands.sort(key=lambda r: ((other_hdr(r), near(r.resolution)) if fit and fit.donor else (near(r.resolution), other_hdr(r)),
                              () if fit and fit.donor  # a live rebuild's source replaces nothing: no size order
                              else size_tier(r, row, limit, (r.link or r.guid) in pack_ids),
                              bool(fit and fit.kept_first) and not indexers.kept(r),
                              (r.link or r.guid) in pack_ids or not prefer_hevc(r, row),
                              _clean(r.title) == own_name, -audio_alike(r.title, own_name), _clean(r.title), r.link))
    counted: list[frozenset] = []
    best = 0
    fails = 0
    dead = 0
    refused = 0
    candidate = None
    verified: list[dict] = []  # every counted candidate, best first (a backup list takes several)
    for rel in cands if own_ids is not None else ():
        if stop_at and len(counted) >= stop_at:
            break
        try:
            ids, raw = indexers.fetch_nzb_ids(rel)
        except GrabBudgetSpent as e:
            unsure = True
            drop(rel, NZB_WAITS if isinstance(e, NzbWait) else "not checked: the grab budget is spent")
            continue
        except BadRelease:
            dead += 1  # known to have no NZB: no restore path, and no grab was spent
            drop(rel, "no NZB behind the listing")
            continue
        except NotNzb:
            # one page that is no NZB may be a maintenance page: only a strike, so the
            # path is unchecked. Dead once the strike confirms (no NZB on two nights)
            if indexers.is_bad(rel):
                dead += 1
                drop(rel, "no NZB behind the listing")
            else:
                unsure = True
                drop(rel, "not checked: the indexer sent no NZB")
            fails += 1
            if fails >= MAX_FAILED_GRABS:
                unsure = True  # the rest were not asked
                break
            continue
        except ItemFailed:
            dead += 1  # the indexer says the item is gone (300, 404, 410): a dead one
            drop(rel, "the indexer says it is gone")
            fails += 1
            if fails >= MAX_FAILED_GRABS:
                unsure = True  # the rest were not asked
                break
            continue
        except _ERRORS:
            unsure = True
            drop(rel, "not checked: the NZB could not be fetched")
            fails += 1
            if fails >= MAX_FAILED_GRABS:
                break
            continue
        if (rel.link or rel.guid) in pack_ids:
            raw = episode_nzb(raw, ident["season"], ident["episode"], local_name=release_name_of(row),
                              air_date=ident.get("air_date"), absolute=ident.get("absolute"),
                              alt_numbers=ident.get("alt_numbers") or (), span=ident.get("span") or 0)
            if raw is None:
                dead += 1
                drop(rel, "the pack holds no file of the episode")
                continue
            ids = nzb_segment_ids(raw)
        if not ids or ids & own_ids:
            drop(rel, "the same upload as ours")
            continue  # the same upload (or nothing to compare)
        if any(ids & c for c in counted):
            continue  # the same upload as one already counted
        if verify is not None:
            v = verify(raw)
            if v is None:
                unsure = True  # a provider could not be asked: more tries would not help
                drop(rel, "not checked: a provider did not answer")
                break
            if not v:
                dead += 1  # an alternative whose articles are gone is no restore path
                drop(rel, "articles gone")
                if why["articles gone"] == max_gone:
                    break
                continue
        if fit and fit.accept is not None:
            no = fit.accept(rel, raw)
            if no:
                unfit += 1
                refused += 1
                drop(rel, str(no))
                if refused >= fit.max_refused:
                    break  # each refusal cost an import: the rest are not tried
                continue
        counted.append(ids)
        best = max(best, rel.resolution)
        verified.append({"title": rel.title, "nzb": raw, "resolution": rel.resolution})
        if candidate is None:
            candidate = verified[0]
    count = len(counted)
    if not count and not unsure and getattr(found, "saved", False):
        # an answer kept for days, and nothing in it is usable: ask the indexers, and try what is new since
        now = _search(indexers, ident, _enough_for(row, ident), fresh=True)
        sc = score_restore(row, indexers, own_ids, stop_at, _newer(now, found), verify, fit, packs, max_gone)
        if sc["count"] or sc["unsure"]:
            return sc
        found.saved = False  # the indexers were asked just now and have nothing more
    downgrade = bool(count) and 0 < best < src_res
    if count:
        note = f"{count} alternative(s), best {best}p"
        if downgrade:
            note += f" (no {src_res}p alternative: {best}p is the last resort)"
    elif unsure:
        note = "restore path unchecked (an indexer or NZB did not answer)"
    elif dead and unfit:  # both: a note naming only one would hide the other
        note = (f"alternatives found but none can be restored: no NZB or articles gone ({dead}), "
                f"not the same cut with the same sound ({unfit})")
    elif dead:
        note = f"alternatives found but none can be restored: no NZB or articles gone ({dead})"
    elif unfit:
        note = f"alternatives found but none is the same cut with the same sound ({unfit})"
    elif below:
        note = f"only below-floor alternatives ({below}), floor {floor}p"
    else:
        note = "no alternative release found"
    return {"count": count, "floor": floor, "best": best, "downgrade": downgrade,
            "below_floor": below, "dead": dead,
            "partial": partial, "unsure": unsure, "note": note, "candidate": candidate,
            "candidates": verified, "rejected": rejected, "why": why}


def spot_ok(raw: bytes, cfgs, pool: bool = False, size: int | None = None) -> bool | None:
    """``usenet_read.spot_check`` as a yes, a no or None (a provider did not answer)."""
    try:
        return not spot_check(raw, cfgs, pool=pool, size=size)
    except Exception:  # noqa: BLE001  # no answer says nothing about the articles
        return None


def whole_copy(raw: bytes, stats, tmp_dir: str, size: int | None = None) -> bool | None:
    """Does this upload name every part, with every article on EACH of two or more providers and a few of them right by
    their checksum? None: it cannot be told (one provider only, or one that did not answer)."""
    cfgs = [x for s in stats for x in s.cfgs]
    if len(cfgs) < 2:
        return None

    def each(path):
        return {"total": 1, "missing": 0 if all(s.whole_on_each(path) for s in stats) else 1}
    return not nzb_gap(raw, size) and (_stat_ok(raw, [("each", each)], tmp_dir, {}) and spot_ok(raw, cfgs, size=size))


def find_twin(*a, **kw):
    """The first of ``find_twins``, or None."""
    return next(iter(find_twins(*a, **kw)), None)


def find_twins(found, name: str, own_ids: frozenset, lib_path: str, *, indexers, importer,
               reader, verify, grabs: int = TWIN_GRABS, own_link: str | None = None,
               uses_path=None, same=None, want: int = 1, unsure: dict | None = None) -> list:
    """A second upload of the very same file, for a promote to read from when the first
    one fails. It has the same release name, no message-id in common with ``own_ids``,
    ``verify(raw)`` says every article is there, and once imported it has the local
    file's size and the local file's bytes at TWIN_SAMPLES places. A promote still checks
    every chunk it reads from it against the chunk list. `same(path)` takes the place of the
    bytes' comparison for a file that is offloaded (`lib_path` is then its stub, for the size).

    Best effort: returns up to ``want`` of {title, nzb, remote_path}, and raises nothing of its
    own. At most ``grabs`` NZBs are downloaded (one that is stored costs nothing); the listing ``own_link``
    names (the one our upload came from) is never grabbed again. ``unsure`` takes what kept a listing
    from being judged (an NZB not had now, no answer): fewer than ``want`` is then no final answer.
    Its "altmount_suspect" is the content key of an upload AltMount failed though our checks passed."""
    unsure = {} if unsure is None else unsure
    try:
        size = os.path.getsize(lib_path)
    except OSError:
        return []
    seen: list[frozenset] = []
    got: list[dict] = []
    for rel in _find_exact(found, name, size):
        if own_link and rel.link == own_link:
            continue
        if getattr(rel, "fallback", False):
            continue  # found by a title search only: maybe a same-named show
        if grabs <= 0:
            unsure["NZB limit"] = ""
            break
        had = getattr(indexers, "grabs", None)
        try:
            ids, raw = indexers.fetch_nzb_ids(rel)
        except NzbTaken:  # never downloaded again: no later night has it
            continue
        except NzbWait:
            unsure["an NZB has to wait"] = ""
            continue
        except GrabBudgetSpent:
            unsure["grab budget"] = ""
            break
        except BadRelease:  # found without an NZB on two nights
            continue
        except _ERRORS as e:
            unsure[type(e).__name__] = ""
            continue
        finally:
            grabs -= had is None or indexers.grabs > had  # so the next night gets further down the list
        if not ids or ids & own_ids or any(ids & s for s in seen):
            continue  # our own upload, or one already tried
        seen.append(ids)
        if nzb_problem(raw, size):
            _strike(indexers, rel)
            continue
        if getattr(indexers, "is_bad", lambda r: False)(_content_rel(content_key(raw))):
            continue  # struck before, whichever indexer lists it
        path = None  # bound before verify, which can raise too: the handler below drops it
        try:
            v = verify(raw)
            if v is None:
                unsure["no answer from a provider"] = ""
                break  # a provider could not be asked: more tries would not help
            if not v:
                continue
            pacing.give_way()
            path = importer.import_nzb(raw, f"{name}.twin{len(got) + 1}", want_size=size)  # a path of its own: the same name would be the first upload's
            if reader.size(path) != size or not (same(path) if same else _same_samples(reader, path, lib_path, size)):
                _drop_import(importer, path, uses_path)
                continue  # the same name, other bytes (a repack, say)
        except _ERRORS as e:
            if isinstance(e, ImportFailed):  # as for our own upload: no proof that this one is bad
                unsure["altmount_suspect"] = content_key(raw)
            else:
                unsure[type(e).__name__] = ""
            _drop_import(importer, path, uses_path)
            continue
        got.append({"title": rel.title, "nzb": raw, "remote_path": path})
        if len(got) >= want:
            break
    return got


def _same_samples(reader, remote_path: str, lib_path: str, size: int) -> bool:
    n = min(_READ, size)
    k = TWIN_SAMPLES if size > n else 1
    offs = sorted({(size - n) * i // max(1, k - 1) for i in range(k)})
    with open(lib_path, "rb") as f:
        for off in offs:
            if reader.read_range(remote_path, off, n) != os.pread(f.fileno(), n, off):
                return False
    return True


def content_key(raw: bytes) -> str:
    """One upload, whichever indexer lists it: a hash of its sorted message-ids."""
    try:
        ids = sorted(nzb_segment_ids(raw))
    except ParseError:
        return hashlib.sha256(raw).hexdigest()
    return hashlib.sha256("\n".join(ids).encode()).hexdigest()


def _content_rel(key: str) -> Release:
    """A stand-in listing for an upload's content key, so strikes (and doubts) about the upload
    are kept by the indexers' own mark store."""
    return Release(title="", guid=key, size=0, indexer="nzb-content", resolution=0)


def _strike(indexers, rel, ttl: float | None = None, why: str | None = None) -> None:
    """An unusable NZB (bad byte counts, the wrong size, an upload that is not L) marks its
    listing bad at once, until BAD_TTL_S (or ``ttl`` seconds) passes, when the client keeps
    such marks. ``why`` is the one word a later qualify logs when it passes the listing over."""
    fn = getattr(indexers, "strike", None)
    if not fn:
        return
    full = {k: v for k, v in (("ttl", ttl), ("why", why)) if v is not None}
    for kw in (full, {k: v for k, v in full.items() if k == "ttl"}, {}):
        try:
            fn(rel, **kw)
            return
        except TypeError:  # a client without reasons, or with one lifetime for every mark
            if not kw:
                raise


def _bad_why(indexers, rel) -> str | None:
    fn = getattr(indexers, "bad_why", None)
    try:
        return fn(rel) if fn else None
    except Exception:  # noqa: BLE001  # only a word for the log
        return None


def strike_uploads(indexers, keys, why: str = "par2_repaired") -> int:
    """Each upload (content key) struck at once, whichever indexer lists it. Returns how many."""
    keys = list(dict.fromkeys(str(k) for k in keys if k))
    for key in keys:
        _strike(indexers, _content_rel(key), why=why)
    return len(keys)


def doubt_uploads(indexers, keys) -> int:
    """The uploads (content keys) AltMount failed to import on a night that was not an
    AltMount incident: one doubtful mark each. AltMount-only evidence is not proof the release
    is bad, so one night strikes nothing; a mark a night later (at least BAD_CONFIRM_S on)
    confirms it, and the upload is then struck, whichever indexer lists it. Returns how many
    are now struck."""
    fn = getattr(indexers, "suspect", None)
    if not fn:
        return 0
    struck = 0
    for key in dict.fromkeys(str(k) for k in keys if k):
        rel = _content_rel(key)
        try:
            hit = fn(rel, why="altmount_suspect")
        except TypeError:  # a client without reasons
            hit = fn(rel)
        struck += bool(hit)
    return struck


def pack_scope(rel, name: str):
    """The listing of a season pack as THIS row sees it, for a strike or an ``is_bad`` check:
    a pack that lacks one episode, or whose episode is not this file's bytes, is bad for that
    episode only. Striking the shared listing would make every other episode of the season
    fail to grab it."""
    ident = rel.guid or hashlib.sha256((rel.link or "").encode()).hexdigest()
    return replace(rel, guid=f"{ident}#ep:{hashlib.sha256(name.encode()).hexdigest()[:16]}")


def pack_is_bad(indexers, name: str):
    """``is_bad`` for pack listings of one row: bad for everyone (no NZB behind it) or for
    this row's episode."""
    fn = getattr(indexers, "is_bad", None)
    if fn is None:
        return None
    return lambda rel: bool(fn(rel) or fn(pack_scope(rel, name)))


def score_with_packs(row: dict, indexers, own_ids, *, stop_at=None, found=None, verify=None,
                     fit: Fit | None = None, pack_search=None) -> dict:
    """``score_restore`` over the episode's own listings and, when they give no way back
    (and say they were complete), over the season pack listings of its season: a show kept as
    season packs has its restore path in a pack. Raises what the pack search raises, so a caller
    reads "an indexer could not be asked" as unsure, never as "no restore path"."""
    sc = score_restore(row, indexers, own_ids, stop_at=stop_at, found=found, verify=verify, fit=fit)
    rid = identity(row)
    if sc["count"] >= 1 or sc["unsure"] or rid["season"] is None or rid["episode"] is None:
        return sc
    pk = pack_search() if pack_search else _search_packs(indexers, rid)
    sc2 = score_restore(row, indexers, own_ids, stop_at=stop_at, found=[], verify=verify, fit=fit,
                        packs=pk)
    if not sc2["count"] and not sc2["unsure"] and getattr(pk, "saved", False):  # as in score_restore
        kept, pk = pk, _newer(_search_packs(indexers, rid, fresh=True), pk)
        sc2 = score_restore(row, indexers, own_ids, stop_at=stop_at, found=[], verify=verify, fit=fit,
                            packs=pk)
        kept.saved = bool(sc2["unsure"] or pk.partial)
    if not sc2["count"] and getattr(pk, "partial", False):
        sc2["unsure"] = sc2["partial"] = True  # an indexer was not asked: not a "no"
    return sc2 if (sc2["count"] or sc2["unsure"] or sc2["partial"]) else sc


def size_in_ratio(size: int, local_size: int | None) -> bool:
    """Is ``size`` within SIZE_RATIO_MIN..SIZE_RATIO_MAX of the local file's size? An
    unknown size on either side (<= 0 or None) is not held against the candidate."""
    if not local_size or local_size <= 0 or not size or size <= 0:
        return True
    return SIZE_RATIO_MIN <= size / local_size <= SIZE_RATIO_MAX


# What a re-poster or a torrent site hangs on the end of a release name, which is no part of
# it: "[eztv]", "{{password}}", "-xpost", ".mkv". The release is the same; the byte compare
# after the import proves it.
_NAME_TAIL = re.compile(
    r"(?:\s*\[[^\]]*\]|\s*\{\{[^}]*\}\}|[ ._-](?:xpost|obfuscated|scrambled|postbot|rp|repost)"
    r"|\.(?:mkv|mp4|avi|m4v|nzb))+\s*$", re.I)


def bare_name(name: str) -> str:
    return _NAME_TAIL.sub("", name or "")


def _same_name(title: str, name: str) -> bool:
    """Is a listing called ``title`` named like the release ``name``? Cleaned two ways, and
    either agreeing is a match: punctuation and "&" dropped ("Foo.&.Bar" is "Foo.Bar"), or
    the indexer search's way, apostrophes dropped and "&" read as "and" ("Rock.&.Roll" is
    "Rock.and.Roll"). A re-poster's tag after the name is not part of it (``bare_name``)."""
    title, name = bare_name(title), bare_name(name)
    return _clean(title) == _clean(name) or _nz_clean(title) == _nz_clean(name)


def _takeable(indexers, rel, name: str, local_size: int | None) -> bool:
    """Is ``rel`` a listing named like the release that the exact-NZB step can take: its size within the
    sane ratio of ours, and not struck? Only such a one lets a search stop before the backup indexers
    (a wrong-size or struck listing on the primary hid a healthy one on a backup)."""
    is_bad = getattr(indexers, "is_bad", None)
    return (_same_name(rel.title, name) and size_in_ratio(getattr(rel, "size", 0), local_size)
            and not (is_bad and is_bad(rel)))


def _named_listings(indexers, name: str, local_size: int | None) -> list:
    """Listings named like ``name`` found by searching the indexers for the name itself, or []
    (also when they cannot be asked: the id search already gave the verdict). Best effort."""
    ask = getattr(indexers, "search_name", None)
    if ask is None:
        return []
    try:
        found = ask(re.sub(r"[ ._]+", " ", bare_name(name)).strip(),
                    enough=lambda rels: any(_takeable(indexers, r, name, local_size) for r in rels))
        return list(_find_exact(found, name, local_size))
    except _ERRORS:
        return []


def _find_exact(found, name: str, local_size: int | None = None):
    """Listings named like the release (``_same_name``) and, when the local size is known, a
    listing size within the sane ratio of it (same title, other edition: skipped)."""
    for rel in found:
        if _same_name(rel.title, name) and size_in_ratio(getattr(rel, "size", 0), local_size):
            yield rel


# Words after a "-" in a release name that are no release group: the tail of a source tag
# (WEB-DL, Blu-Ray, HD-DVD, DTS-HD) or a re-poster's tag.
_NOT_GROUP = frozenset({"dl", "ray", "rip", "dvd", "hd", "web", "obfuscated", "scrambled",
                        "xpost", "repost", "rp", "postbot"})


def _dash_words(name: str) -> list:
    """The word right after each "-" of a release name, last first (lowercase)."""
    out = []
    for part in reversed(name.split("-")[1:]):
        m = re.match(r"[A-Za-z0-9]+", part)
        if m:
            out.append(m.group().lower())
    return out


def _group(name: str) -> str | None:
    """The release group of a release name ("...x264-GRP" is "grp"), or None."""
    return next((w for w in _dash_words(name) if w not in _NOT_GROUP), None)


def _has_group(name: str) -> bool:
    """A real release group: not none, not a resolution ("Bluray-2160p"), not an arr's own file name ("Title (2020) WEBDL-1080p")."""
    g = _group(name)
    return bool(g) and not re.fullmatch(r"\d{3,4}[pi]", g) and not re.search(r"\(\d{4}\)\s+\S+-\d{3,4}p", name)


def _num(v) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    m = re.search(r"[0-9]+", str(v))
    return int(m.group()) if m else None


def _same_show(rel, ident: dict, as_pack: bool = False) -> bool:
    """False when a listing is another show by what it says of itself. The indexer's own
    tvdbid, season and episode attributes, when it sends them, must be the row's. And for an
    episode without a tvdb id (searched by title alone), a year between the title and the
    episode number must be the row's year: "Show.2019.S02E05" is a same-named show of 2019,
    and a row without a year takes no such listing."""
    tvdb = _num(ident.get("tvdb_id")) or None
    theirs_tvdb = getattr(rel, "tvdbid", None)
    if theirs_tvdb is not None and tvdb is not None and theirs_tvdb != tvdb:
        return False
    ts, te = getattr(rel, "season", None), getattr(rel, "episode", None)
    if as_pack:
        # a season pack is no one episode: only its show and season count (an indexer may
        # send episode 0 for it)
        s0 = _num(ident.get("season"))
        if ts is not None and s0 is not None and ts != s0 \
                and not any(ts == a for a, _ in ident.get("alt_numbers") or ()):
            return False
        ts = te = None
    # the numbering the arr has now, or the one the file was released under (a renumber)
    pairs = [(_num(ident.get("season")), _num(ident.get("episode"))),
             *(ident.get("alt_numbers") or ())]
    if ts is not None or te is not None:
        if not any((ts is None or s_ is None or ts == s_) and (te is None or e_ is None or te == e_)
                   for s_, e_ in pairs):
            return False
    if tvdb or ident.get("season") is None or ident.get("episode") is None:
        return True
    m = re.match(r"((?:19|20)[0-9]{2}) ", _after_title(rel.title, ident.get("title")) + " ")
    return m is None or _num(ident.get("year")) == int(m.group(1))


def _looks_obfuscated(title: str) -> bool:
    """A listing name that is one long token with digits (a hash, a random string): it says
    nothing about the release, so only its size can place it."""
    parts = _nz_clean(title).split()
    return len(parts) == 1 and len(parts[0]) >= 16 and any(c.isdigit() for c in parts[0])


# the kind of source a release name says, first match wins: a WEB-DL, a WEBRip, a disc encode and a remux are other files
_SOURCE_KINDS = tuple((k, re.compile(r"(?i)(?<![a-z0-9])(?:" + p + r")(?![a-z0-9])")) for k, p in (
    ("remux", r"remux"), ("webrip", r"web[ ._-]?rip"), ("webdl", r"web[ ._-]?dl|web"),
    ("bluray", r"blu[ ._-]?ray|bd[ ._-]?rip|br[ ._-]?rip|bd(?:25|50|66|100)?"), ("hdtv", r"hdtv"), ("dvd", r"dvd(?:rip)?")))


def source_kind(name: str) -> str | None:
    return next((k for k, rx in _SOURCE_KINDS if rx.search(name)), None)


def _find_loose(found, name: str, ident: dict, local_size: int | None, limit: int = LOOSE_GRABS,
                *, is_bad=None, pool: int = LOOSE_POOL):
    """Up to ``limit`` listings that are not named like the local release but could be it,
    best first. Needs a known local size and a known listing size near it (0.99-1.15, where
    NZB overhead puts a real upload). Ranked: the same title, release group, cut and language
    first, then obfuscated names; nearest the typical overhead first inside a tier. A listing
    with a different, readable name (another title, group or cut) is never a candidate, nor
    one the indexer says is another show (``_same_show``), nor one only a title search found
    (``Release.fallback``). Of the best ``pool`` (struck ones included: the most a row ever
    tries), those ``is_bad`` says are struck are dropped before ``limit`` is applied. This only
    chooses what to grab; identity is proven after import, as for any candidate."""
    if not local_size or local_size <= 0:
        return []
    title = ident.get("title")
    own_ed = edition_of(name, title)
    own_lang = language_tags(name, title)
    own_group = _group(name)
    ranked = []
    # a movie with no release group in its name: a listing of the same title and year, resolution and source kind (a WEB-DL
    # is not a disc encode), edition and language, at 1.00 to 1.12 times our size, may be the same upload under another name
    unnamed = not _has_group(name) and ident.get("season") is None and ident.get("episode") is None and bool(title)
    want_res, want_kind = source_resolution({"release_name": name}), source_kind(name)
    for rel in found:
        if getattr(rel, "fallback", False):
            continue
        size = getattr(rel, "size", 0) or 0
        if size <= 0 or not LOOSE_RATIO_MIN <= size / local_size <= LOOSE_RATIO_MAX:
            continue
        if _same_name(rel.title, name):
            continue  # an exact listing: the exact pass owns it
        if not _same_show(rel, ident):
            continue
        if (title and own_group and own_group in _dash_words(rel.title)
                and _matches(rel.title, ident, getattr(rel, "no_id", False), getattr(rel, "imdb", None))
                and edition_of(rel.title, title) == own_ed
                and language_tags(rel.title, title) == own_lang):
            tier = 0
        elif _looks_obfuscated(rel.title):
            tier = 1
        elif (unnamed and want_res and want_kind and rel.resolution == want_res and source_kind(rel.title) == want_kind
              and local_size <= size <= local_size * LOOSE_NAMELESS_MAX
              and _matches(rel.title, ident, getattr(rel, "no_id", False), getattr(rel, "imdb", None))
              and edition_of(rel.title, title) == own_ed and language_tags(rel.title, title) == own_lang):
            tier = 2
        else:
            continue
        ranked.append((tier, abs(size / local_size - LOOSE_RATIO_TYPICAL), rel))
    ranked.sort(key=lambda t: (t[0], t[1]))
    last = [t for t in ranked if t[0] == 2][LOOSE_NAMELESS_POOL:]  # beyond the best two: never tried
    ranked = [t for t in ranked if not any(t is x for x in last)]
    picked = [r for _, _, r in ranked[:pool]]
    if is_bad is not None:
        picked = [r for r in picked if not is_bad(r)]
    return picked[:limit]


def _find_pack(found, name: str, ident: dict, local_size: int | None, limit: int = PACK_GRABS, *,
               is_bad=None):
    """Up to ``limit`` season pack listings that could hold the row's episode, best first: a
    pack of the row's season of the same show, at least the local file's size, not one the
    indexer says is another show or only a title search found. Ranked by the release group of
    the local name, then the source's resolution, then the smaller pack. The episode is cut
    out of the NZB after the grab (``episode_nzb``); the byte compare after import proves it."""
    season = ident.get("season")
    if season is None or ident.get("episode") is None:
        return []
    own_group = _group(name)
    want_res = source_resolution({"release_name": name})
    ranked = []
    for rel in found:
        if getattr(rel, "fallback", False) or not _same_show(rel, ident, as_pack=True):
            continue
        if not pack_matches(rel.title, ident.get("title") or "", season, ident.get("alt_titles") or (),
                            strict=getattr(rel, "no_id", False)):
            continue
        size = getattr(rel, "size", 0) or 0
        if size <= 0 or (local_size and size < local_size * LOOSE_RATIO_MIN):
            continue
        if is_bad is not None and is_bad(rel):
            continue
        ranked.append((own_group is None or own_group not in _dash_words(rel.title),
                       bool(want_res) and rel.resolution != want_res, size, rel.title, rel))
    ranked.sort(key=lambda t: t[:4])
    return [t[-1] for t in ranked[:limit]]


# par2 files by subject: ".par2", or a recovery volume whose name lost the extension
_PAR2_SUBJECT = re.compile(r"\.par2|\.vol\d+[+-]\d+", re.I)
# a RAR set's file name down to the set: ".part03.rar", ".rar", ".r07" and ".007" are volumes
_VOLUME_TAIL = re.compile(r"\.(?:part\d+\.rar|rar|r\d{2,3}|\d{3})(?![a-z0-9]).*$", re.I)


def nzb_problem(raw: bytes, local_size: int | None) -> str | None:
    """Why this NZB must not be imported, or None. It needs segment byte counts (an NZB
    without them makes the importer fail with "total size is zero"), and some part of its
    non-par2 files must be within the sane size ratio of the local file: one file, the files
    of one RAR set together (volumes are counted per set, so an NZB holding the file's set
    and a sample or extras passes), or all of them together. A file of another size, or
    files that add up to none, is refused."""
    total = 0
    files: list[tuple[str, int]] = []  # (set, bytes) of each non-par2 file
    for _, el in ET.iterparse(io.BytesIO(raw), events=("end",)):
        if el.tag.rsplit("}", 1)[-1] != "file":
            continue
        n = 0
        for seg in el.iter():
            if seg.tag.rsplit("}", 1)[-1] == "segment":
                try:
                    n += max(0, int(seg.get("bytes") or 0))
                except ValueError:
                    pass
        total += n
        subject = el.get("subject") or ""
        if not _PAR2_SUBJECT.search(subject) and n > 0:
            q = re.search(r'"([^"]+)"', subject)
            files.append((_VOLUME_TAIL.sub("", (q.group(1) if q else subject).strip().lower()), n))
        el.clear()
    if total <= 0:
        return "zero_size"
    sets: dict[str, int] = {}
    for key, n in files:
        sets[key] = sets.get(key, 0) + n
    if not files or not any(size_in_ratio(s, local_size)
                            for s in (*(n for _, n in files), *sets.values(), sum(sets.values()))):
        return "size_out_of_ratio"
    return None


def sha256_file(path: str, stop=None) -> str:
    """SHA-256 of a file, from a fresh read of every byte."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if stop is not None and stop():
                raise Stopping()
            b = f.read(_READ)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def local_size_of(path) -> int:
    try:
        return os.path.getsize(str(path))
    except OSError:
        return -1  # compare_remote reports it


def _pread_all(fd: int, n: int, off: int) -> bytes:
    out = bytearray()
    while len(out) < n:
        b = os.pread(fd, n - len(out), off + len(out))
        if not b:
            break
        out += b
    return bytes(out)


def hole_in_l(want: bytes, theirs: bytes) -> bool:
    """Does ``want`` (L) differ from ``theirs`` (the upload) only where L is zero, in at
    least HOLE_MIN bytes? Then L is the damaged side: its download zero-filled what the
    upload holds. Stops at the first byte where L holds data the upload does not."""
    if len(want) != len(theirs):
        return False
    hit, blk = 0, 4096
    for i in range(0, len(want), blk):
        a, b = want[i:i + blk], theirs[i:i + blk]
        if a == b:
            continue
        for x, y in zip(a, b):
            if x != y:
                if x:
                    return False
                hit += 1
    return hit >= HOLE_MIN


def compare_remote(reader, remote_path: str, lib_path: str, *, chunk: int | None = None,
                   rereads: int | None = None, workers: int | None = None,
                   sleep=time.sleep, usenet=None, fault_pauses=None, only=None, halt=None) -> dict:
    """Compare the remote copy with ``lib_path`` byte for byte, by range reads.

    Range reads are how tierfs plays the file, so they are what has to be right. AltMount
    zero-fills a segment it could not fetch in time and still answers 206, so one read
    that differs proves nothing: the chunk is read again, each time with a fresh request,
    up to ``rereads`` times. A chunk that then matches counts as ``fixed``.

    AltMount has also served the same wrong bytes for a chunk on every read for minutes
    while the articles held L's bytes (a segment restarted mid-read, its head served
    again where its tail belongs). So a chunk that stays wrong is put to ``usenet(off, n)``
    (``UsenetFile.read``: the bytes the upload really holds, CRC-checked) when it is given:
      the upload is not L there   -> "mismatch", whatever the reads said;
      the upload is L there       -> AltMount's fault, not the copy's. The chunk is read
                                     again after each of ``fault_pauses``; right then, it
                                     counts as fixed (and in ``read_faults``); still wrong,
                                     the result is "read_fault";
      it cannot tell (CannotTell) -> as without it.

    ``result`` is one of:
      "ok"          every chunk matched (after rereads);
      "size"        the remote size is not L's;
      "mismatch"    a chunk came back the same wrong bytes on every read, or the upload
                    itself differs from L: the copy is not L;
      "local_damaged" the upload differs from L only where L is zeroed (HOLE_MIN bytes or
                    more) and the copy AltMount serves is the upload's bytes: L is the
                    damaged side, a download that zero-filled lost articles;
      "unstable"    a chunk came back different on each read and never right: a flaky
                    read path, not proof that the copy is bad;
      "read_fault"  the upload is L, but AltMount kept serving other bytes for a chunk:
                    not proof that the copy is bad either.
    The first chunk that cannot be made to match ends the compare (``first_bad`` is its
    offset; ``zero_filled`` says whether the remote bytes hold a zero run that L lacks;
    ``usenet`` is what the upload said for it: "same", "differ" or None, and ``usenet_why``
    why it said nothing: the CannotTell reason, or "error").
    ``only``: the chunk offsets to compare (multiples of ``chunk``) instead of every chunk.
    Read errors that outlast the rereads raise AltMountError. ``halt()`` true: Stopping, never a verdict.
    """
    chunk = chunk or HASH_CHUNK
    rereads = HASH_REREADS if rereads is None else rereads
    workers = workers or HASH_WORKERS
    fault_pauses = HASH_FAULT_PAUSES if fault_pauses is None else fault_pauses
    local_size = os.path.getsize(lib_path)
    remote_size = reader.size(remote_path)
    out = {"result": "ok", "chunks": 0, "rereads": 0, "fixed": 0, "first_bad": None,
           "zero_filled": False, "remote_size": remote_size, "local_size": local_size,
           "read_faults": 0, "usenet": None, "usenet_why": None}
    if remote_size != local_size:
        out["result"] = "size"
        return out
    stop = threading.Event()
    faults = []  # chunks whose wrong bytes were AltMount's
    fmu = threading.Lock()

    def upload_says(off, n, want):
        """("same", None, bytes) when the upload holds L's bytes here, ("differ", None,
        bytes) when not, (None, why, None) when it cannot be asked (why: the CannotTell
        reason, or "error")."""
        if usenet is None:
            return None, None, None
        try:
            theirs = usenet(off, n)
        except CannotTell as e:
            return None, str(e)[:80] or "cannot tell", None
        except Exception:  # best effort: a fault in here is never a verdict on the copy
            return None, "error", None
        return ("same" if theirs == want else "differ"), None, theirs

    def wait_out(off, n, want, done):
        """Read a chunk the upload has right again after each pause. True when it comes
        right."""
        with fmu:
            faults.append(off)
            if len(faults) > HASH_FAULT_MAX:
                return False
        for pause in fault_pauses:
            while pause > 0 and not stop.is_set():  # a second at a time: a stop does not wait out minutes
                if halt is not None and halt():
                    raise Stopping()
                sleep(min(1.0, pause))
                pause -= 1.0
            if stop.is_set():
                return False
            done[0] += 1
            try:
                got = reader.read_range(remote_path, off, n)
            except AltMountError:
                continue
            if got == want:
                return True
        return False

    def one(fd, off):
        if halt is not None and halt():
            raise Stopping()
        if stop.is_set():
            return None
        n = min(chunk, local_size - off)
        want = _pread_all(fd, n, off)
        seen = []
        for attempt in range(rereads + 1):
            if attempt:
                sleep(HASH_REREAD_PAUSE * attempt)
            pacing.give_way()
            try:
                got = reader.read_range(remote_path, off, n)
            except AltMountError:
                if attempt == rereads:
                    if not seen:
                        raise
                    break
                continue
            if got == want:
                return {"off": off, "rereads": attempt, "bad": None}
            seen.append(got)
        z = _ZEROS[:max(1, min(len(_ZEROS), n))]
        zero = any(z in g and z not in want for g in seen)
        says, why, theirs = upload_says(off, n, want)
        if says == "differ":
            # L zeroed where the upload's CRC-checked bytes hold data: the hole is in L (a
            # download that zero-filled a lost article), not in the upload
            hole = hole_in_l(want, theirs)
            return {"off": off, "rereads": rereads, "bad": "local_damaged" if hole else "mismatch",
                    "zero": zero, "usenet": says}
        if says == "same":
            done = [0]
            if wait_out(off, n, want, done):
                return {"off": off, "rereads": rereads + done[0], "bad": None, "fault": True}
            if stop.is_set():
                return None
            return {"off": off, "rereads": rereads + done[0], "bad": "read_fault",
                    "zero": zero, "usenet": says}
        # the same wrong bytes twice is a bad copy; one wrong read among errors is not
        same = len({hashlib.sha256(g).digest() for g in seen}) == 1 and \
            (len(seen) >= 2 or rereads == 0)
        # with no word from the upload, the same bytes on every read that differ from L
        # only where L is zeroed still put the hole in L: another upload differs elsewhere
        bad = ("local_damaged" if hole_in_l(want, seen[0]) else "mismatch") if same else "unstable"
        return {"off": off, "rereads": rereads, "bad": bad, "zero": zero, "usenet_why": why}

    fd = os.open(lib_path, os.O_RDONLY)
    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = [ex.submit(one, fd, off) for off in (range(0, local_size, chunk) if only is None else only)]
            try:
                for f in futs:  # in offset order, so first_bad is the lowest bad chunk
                    r = f.result()
                    if r is None:
                        continue
                    out["rereads"] += r["rereads"]
                    if r["bad"]:
                        out.update(result=r["bad"], first_bad=r["off"], zero_filled=r["zero"],
                                   usenet=r.get("usenet"), usenet_why=r.get("usenet_why"))
                        stop.set()
                        break
                    out["chunks"] += 1
                    out["fixed"] += 1 if r["rereads"] else 0
                    out["read_faults"] += 1 if r.get("fault") else 0
            finally:
                stop.set()  # an error or a bad chunk: the queued reads are skipped
    finally:
        os.close(fd)
    return out


def sample_offsets(row_id: str, size: int, chunk: int | None = None) -> list[int]:
    """The chunks a PAR2-proven qualify reads back: the first, the last and PAR2_SAMPLES
    spread over the file. Fixed per row id, so a retry reads the same ones."""
    chunk = chunk or HASH_CHUNK
    n = max(1, -(-size // chunk))
    picks = {0, n - 1, *random.Random(str(row_id)).sample(range(n), min(PAR2_SAMPLES, n))}
    return [i * chunk for i in sorted(picks)]


class Par2Skip(Exception):
    """The PAR2 cannot prove these bytes; the whole upload is read instead. The reason."""


def _outage(why: str) -> bool:
    """A Par2Skip reason that is about the provider, not about the listing."""
    return "provider" in why and "not on any provider" not in why


PLAN_VERSION = 2  # in the key of a kept PAR2 plan: raise it when what a plan holds (or how it is made) changes
STAT_KEEP_S = 2 * 86400  # a full STAT that found every article lets the nzb step go on without its own, this long (== runner.AHEAD_TTL)


def _stat_mark(raw: bytes, checker) -> str:
    """Name of the kept "all articles there" mark: the upload and the checker's own provider set (host, port, login)."""
    who = ",".join(sorted(f"{c.host}:{c.port}:{c.user}" for c in getattr(checker, "cfgs", ()) if isinstance(c, ProviderCfg)))
    return hashlib.sha256(f"stat|{who}|{content_key(raw)}".encode()).hexdigest()


def _plan_dump(plan: dict) -> dict:
    b = lambda x: base64.b64encode(x).decode()  # noqa: E731
    return {"kind": plan["kind"], "slice": plan["slice"],
            "vols": [[s, n, b(h), b(t)] for s, n, h, t in plan["vols"]],
            "descs": [{"md5": b(d.md5), "md16k": b(d.md16k), "length": d.length, "name": b(d.name),
                       "slices": [b(x) for x in d.slices]} for d in plan["descs"]]}


def _plan_load(j) -> dict | None:
    """A kept plan back, or None for anything that is not one (the plan is then made as ever)."""
    try:
        u = base64.b64decode
        return {"kind": j["kind"], "slice": j["slice"],
                "vols": [(int(s), int(n), u(h), u(t)) for s, n, h, t in j["vols"]],
                "descs": [par2_mod.FileDesc(u(d["md5"]), u(d["md16k"]), int(d["length"]), u(d["name"]),
                                            [u(x) for x in d["slices"]]) for d in j["descs"]]}
    except (TypeError, KeyError, ValueError, AttributeError):
        return None


def par2_plan(usenet, lib_path: str, size: int, store=None, key: str | None = None):
    """``_par2_plan``, kept beside the NZB store under the upload's content ``key``, the size and the MD5 of
    L's first 16 KiB (read every time: a changed L never gets an old plan). A plan that cannot be read back
    is made again; a Par2Skip is never kept. A kept RAR plan still has each volume's start checked in L."""
    get, put = getattr(store, "kept_json", None), getattr(store, "keep_json", None)
    if not (key and get and put):
        return _par2_plan(usenet, lib_path, size)
    try:
        with paths.fopen_noatime(lib_path) as f:  # no time stamp written to the array, no read for the idle clock
            md = hashlib.md5(f.read(16 << 10)).hexdigest()
    except OSError:
        return _par2_plan(usenet, lib_path, size)  # fails as ever
    name = hashlib.sha256(f"par2|v{PLAN_VERSION}|{key}|{size}|{md}".encode()).hexdigest()
    plan = _plan_load(get(name))
    if plan is not None:
        if plan["kind"] == "par2-rar":
            _check_volumes(plan["vols"], plan["descs"], lib_path)
    else:
        plan = _par2_plan(usenet, lib_path, size)
        put(name, _plan_dump(plan))
    plan["kept_as"] = name  # the hash step drops it again when the file does not prove against it
    return plan


def _check_volumes(vols, descs, lib_path: str) -> None:
    known = {(d.length, d.md16k) for d in descs}
    with paths.fopen_noatime(lib_path) as f:  # each volume's length and start, before L is read whole
        for start, ln, head, tail in vols:
            f.seek(start)
            top = (head + f.read(min(ln, 16 << 10)) + tail)[:16 << 10]
            if (len(head) + ln + len(tail), hashlib.md5(top).digest()) not in known:
                raise Par2Skip("no match: a rar volume is not described")


def _par2_plan(usenet, lib_path: str, size: int):
    """Fetch the release's PAR2 index and choose what it says about L. Returns
    {"kind", "slice", "vols": [(start, length, head, tail)], "descs"} (a plain upload is one
    volume, the whole file), or raises Par2Skip. A plain upload: one description with L's length and first-16 KiB MD5.
    A stored RAR set: no description has L's length, so L is rebuilt into its volumes
    (``UsenetFile.rar_volumes``) and each volume must be described. Never a guess: no
    description, two, or any doubt is a Par2Skip."""
    try:
        slice_size, descs = par2_mod.parse(usenet.par2_index())
        with paths.fopen_noatime(lib_path) as f:
            md16k = hashlib.md5(f.read(16 << 10)).digest()
    except par2_mod.Par2Error as e:
        raise Par2Skip(f"par2 unreadable: {e}") from None
    except CannotTell as e:
        raise Par2Skip(f"par2 not fetched: {e}"[:80]) from None
    same = [d for d in descs if d.length == size]
    if len(same) > 1:
        raise Par2Skip("ambiguous: several descriptions of this length")
    if same:
        if same[0].md16k != md16k:
            raise Par2Skip("no match: first 16 KiB differ")
        try:
            # the PAR2 describes the poster's file, not this NZB's list of it: a part the NZB
            # lacks is never STATed and almost never sampled
            usenet.plain_parts()
        except CannotTell as e:
            raise Par2Skip(f"no match, the post cannot be placed: {e}"[:80]) from None
        return {"kind": "par2", "slice": slice_size, "vols": [(0, size, b"", b"")], "descs": same}
    try:
        vols = usenet.rar_volumes()
    except CannotTell as e:
        raise Par2Skip(f"no match, not a stored rar set: {e}"[:80]) from None
    _check_volumes(vols, descs, lib_path)
    return {"kind": "par2-rar", "slice": None, "vols": vols, "descs": descs}


def hash_local_par2(path: str, size: int, plan: dict, stop=None, sink=None):
    """One read of L: its sha256, and the proof against the PAR2 plan. Returns (sha256,
    verdict) with verdict "ok", "mismatch" (a plain upload's full MD5 or a slice MD5 differs)
    or a Par2Skip reason (a RAR volume with no description: the whole upload is read).
    `sink` (ops.PreScan) sees the file's stat at both ends and every block, for the offload to reuse."""
    vols, ss = plan["vols"], plan["slice"]
    sha = hashlib.sha256()
    vm = [hashlib.md5(v[2]) for v in vols]  # each volume's MD5 starts with its head
    got, cur, left = [], hashlib.md5(), ss
    pos = vi = 0
    with open(path, "rb") as f:
        if sink:
            sink.begin(os.fstat(f.fileno()))
        while pos < size:
            if stop is not None and stop():
                raise Stopping()
            b = f.read(min(_READ, size - pos))
            if not b:
                raise OSError("file shorter than its size")
            sha.update(b)
            if sink:
                sink.feed(pos, b)
            if ss:
                mv, i = memoryview(b), 0
                while i < len(b):
                    k = min(left, len(b) - i)
                    cur.update(mv[i:i + k])
                    left, i = left - k, i + k
                    if not left:
                        got.append(cur.digest())
                        cur, left = hashlib.md5(), ss
            for j in range(vi, len(vols)):
                start, ln = vols[j][:2]
                if start >= pos + len(b):
                    break
                a, e = max(pos, start), min(pos + len(b), start + ln)
                vm[j].update(b[a - pos:e - pos])
                if start + ln <= pos + len(b):
                    vi = j + 1
            pos += len(b)
        if sink:
            sink.end(sha.hexdigest(), os.fstat(f.fileno()))
    if ss and left != ss:
        cur.update(b"\0" * left)  # the last slice is summed padded to the slice size
        got.append(cur.digest())
    if ss:
        d = plan["descs"][0]
        return sha.hexdigest(), "ok" if vm[0].digest() == d.md5 and got == d.slices else "mismatch"
    for v, m in zip(vols, vm):
        m.update(v[3])
    want = {(d.length, d.md5) for d in plan["descs"]}
    for (_s, ln, head, tail), m in zip(vols, vm):
        if (len(head) + ln + len(tail), m.digest()) not in want:
            return sha.hexdigest(), "no match: a rar volume is not described"
    if len({m.digest() for m in vm}) != len(vm):
        return sha.hexdigest(), "no match: rar volumes are not distinct"
    return sha.hexdigest(), "ok"


def _background(row: dict, indexers):
    """``indexers.background`` for the look-ahead's and the demotes' own look-ups, else None."""
    return getattr(indexers, "background", None) if row.get("ahead") or "season_wait" in row else None


def qualify(row: dict, **kw) -> QualifyResult:
    """``_qualify_row``, the look-ahead's and the demotes' own look-ups inside ``indexers.background()``:
    they leave the last 15 % of each site's budget to restores and swaps."""
    bg = _background(row, kw.get("indexers"))
    if bg is not None:
        with bg() as seen:
            res = _qualify_row(row, **kw)
        res.budget_only = seen == {"budget"}
        return res
    return _qualify_row(row, **kw)


class _Limited:
    """A STAT checker whose rounds end as "busy" after STAT_ROUND_S (nntp_stat.round_limit)."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def __call__(self, *a, **k):
        with round_limit(STAT_ROUND_S, STAT_RATE):
            return self._inner(*a, **k)

    def check_ids(self, *a, **k):
        with round_limit(STAT_ROUND_S, STAT_RATE):
            return self._inner.check_ids(*a, **k)


def _qualify_row(row: dict, *, reader, importer, indexers, stat_primary, stat_secondary,
            archive_dir: str, clock=time.time, reads=None, uses_path=None,
            par2: bool = True, full_read: bool = True, stop=None) -> QualifyResult:
    """Run the five steps. Every call records an attempt for the row (so ``oldest_first``
    rotates it), whichever way it ends. ``reads`` (a ``bgreads.ReadCounter``): step 3's
    whole-file read takes one from it first and is not started when it is empty. ``par2``
    (TIERING_QUALIFY_PAR2): prove the bytes by the release's PAR2 where it can. ``full_read``
    (TIERING_QUALIFY_FULL_READ): where the PAR2 cannot prove them, read the whole upload back;
    False refuses the row instead (``par2_unproven``, nothing struck, nothing downloaded)."""
    noted: list = []
    laps: list = [("start", time.monotonic())]
    subs: dict = {}
    fields: dict = {}
    bg: list = []

    def hush():  # the restore search beside the read, if one runs, ends here
        if bg:
            bg[1].set()
            bg[0].join()
    if stat_primary is not None:
        stat_primary = _Limited(stat_primary)
    if stat_secondary is not None:
        stat_secondary = _Limited(stat_secondary)
    try:
        res = _qualify(row, noted, laps=laps, subs=subs, reader=reader, importer=importer, indexers=indexers,
                       stat_primary=stat_primary, stat_secondary=stat_secondary,
                       archive_dir=archive_dir, clock=clock, reads=reads, uses_path=uses_path,
                       par2=par2, full_read=full_read, stop=stop, fields=fields, bg=bg)
        if res.reasons == ["no_exact_nzb"] and not row.get("ahead") and not row.get("need_twins"):  # the look-ahead reads nothing of the file
            hush()
            guess = res.fields.get("remote_path")  # an import the refuted guess left behind
            res = _torrent_only(row, res, indexers=indexers, stat_primary=stat_primary,
                                stat_secondary=stat_secondary, archive_dir=archive_dir, reads=reads, stop=stop)
            if res.ok:
                _drop_import(importer, guess, uses_path)
        if not res.ok:  # fields["remote_path"] is only set once our own import succeeded
            for path in (res.fields.get("remote_path"), *(r for r, _ in twins(res.fields) if r)):
                _drop_import(importer, path, uses_path)
        if not row.get("ahead"):  # the look-ahead logs a count per batch, not a line per file
            _log_timings(row, res, laps, subs)
        return res
    except Exception:  # the row is not offloaded: its import is not left in AltMount either
        _drop_import(importer, fields.get("remote_path"), uses_path)
        raise
    finally:
        hush()  # a refused or stopped check does not leave it running
        if not noted:
            fn = getattr(indexers, "note_attempt", None)
            if fn:
                fn(release_name_of(row), "keep")


def _torrent_only(row: dict, res: QualifyResult, *, indexers, stat_primary, stat_secondary,
                  archive_dir: str, reads, stop) -> QualifyResult:
    """A file with no exact NZB that a well-seeded torrent has piece for piece (torrent.find_whole)
    and another Usenet release can rebuild from: ok, with the torrent as its exact copy. Anything
    else (setting off, no torrent, no other release) leaves `res`; a question that could not be
    asked is torrent_unsure."""
    cfg = torrent.load_cfg()
    if cfg and not cfg.offload and row.get("id") in torrent.OFFLOAD_IDS:
        cfg = replace(cfg, offload=True)
    if not (cfg and cfg.offload):
        return res

    def no(reason, **info):
        return QualifyResult(False, [reason], res.fields, {**res.steps, "torrent": {"ok": False, **info}}, res.read_bytes)
    try:
        twin = torrent.find_whole(cfg, row, str(row.get("lib_path") or ""), reads.take if reads else lambda: True, stop=stop)
    except torrent.Stop:
        return no("stopped")
    except (IndexersUnavailable, *_ERRORS) as e:
        return no("torrent_unsure", error=type(e).__name__)
    if not twin:
        return res
    ident, providers = identity(row), present((("secondary", stat_secondary), ("primary", stat_primary)))
    try:
        bad = " ".join(row.get("bad_sources") or ())  # archive paths, named by the sha256 of the NZB
        sc = score_with_packs(row, indexers, frozenset(), stop_at=1, fit=Fit(donor=True),
                              verify=lambda raw: hashlib.sha256(raw).hexdigest() not in bad and _stat_ok(raw, providers, archive_dir, {}),
                              found=_search(indexers, ident, _enough_for(row, ident)),
                              pack_search=lambda: _search_packs(indexers, ident))
        cand = sc.get("candidate")
        path2 = archive_nzb(cand["nzb"], archive_dir, cand["title"]) if sc["count"] >= 1 and cand else None
    except (IndexersUnavailable, *_ERRORS) as e:
        return no("torrent_unsure", error=type(e).__name__)
    if sc["partial"] or (sc["unsure"] and not path2):
        return no("torrent_unsure", why="restore path")
    if not path2:
        return res
    now = time.time()
    return QualifyResult(True, [], {
        "sha256": twin["sha256"], "nzb_path": None, "remote_path": f"/torrent/{twin['info_hash']}", "nzb_path2": path2,
        "restore_score": sc["count"], "restore_note": sc["note"], "last_check_ts": now, "last_stat_ok_ts": now,
        **twin_fields([]),
    }, {"torrent": {"ok": True, "twin": twin}}, int(row.get("size") or 0))


def _log_timings(row, res, laps, subs=None) -> None:
    """One INFO line per qualify: the seconds each step took (the one that refused the row
    last, as ``!step``), so a slow night shows where the time went."""
    laps = laps + [("end", time.monotonic())]
    parts = [f"{n} {t - p:.0f}s" for (_, p), (n, t) in zip(laps, laps[1:]) if n != "end"]
    if not res.ok:
        bad = next((k for k, v in res.steps.items() if isinstance(v, dict) and v.get("ok") is False), "?")
        parts.append(f"!{bad} {laps[-1][1] - laps[-2][1]:.0f}s")
    # where the nzb step's time went: indexer searches, NZB fetches, our own STATs
    sub = ", ".join(f"{k} {n}x {t:.0f}s" for k in ("search", "fetch", "stat", "par2")
                    if (n := (subs or {}).get(k, (0, 0.0))[0]) and (t := subs[k][1]) is not None)
    if sub:
        i = next((j for j, x in enumerate(parts) if x.split()[0] in ("nzb", "!nzb")), None)
        if i is not None:
            parts[i] += f" [{sub}]"
    if (bgt := (subs or {}).get("restore_bg")):  # the search that ran beside the read of our file
        i = next((j for j, x in enumerate(parts) if x.split()[0] == "restore"), None)
        if i is not None:
            parts[i] += f" [search beside the read {bgt[1]:.0f}s]"
    gb = max(0, local_size_of(row.get("lib_path") or "")) / 1e9
    logging.getLogger(__name__).info(
        "qualify %s %.1f GB: %s (%s, %.0fs)", str(row.get("id") or "?")[:8], gb, ", ".join(parts),
        "ok" if res.ok else ",".join(res.reasons), laps[-1][1] - laps[0][1])


def _drop_import(importer, remote, uses_path) -> None:
    """Remove an import this qualify made and no row will use, by AltMount's job id. Best
    effort. ``uses_path(path)`` says whether a row holds the path (remote_path or
    twin_remote_path); without it nothing is removed."""
    try:
        job = getattr(importer, "job_of", lambda _r: None)(remote) if remote and uses_path else None
        if job and not uses_path(remote):
            importer.remove(job)
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).warning("qualify: an unused import could not be removed (%s)",
                                            type(e).__name__)


def _qualify(row: dict, noted: list, *, laps: list, reader, importer, indexers, stat_primary,
             stat_secondary, archive_dir: str, clock=time.time, reads=None,
             uses_path=None, par2: bool = True, full_read: bool = True,
             subs: dict | None = None, stop=None, fields: dict | None = None,
             bg: list | None = None) -> QualifyResult:
    fields = {} if fields is None else fields
    bg = [] if bg is None else bg  # [thread, quit event]: qualify() ends it before it returns
    steps: dict = {}
    name = release_name_of(row)

    def lap(step: str) -> None:
        laps.append((step, time.monotonic()))
    subs = {} if subs is None else subs

    def timed(key, fn, *a):
        """fn(*a), its seconds and call count added to subs[key] (for the qualify line)."""
        t0 = time.monotonic()
        try:
            return fn(*a)
        finally:
            n, t = subs.get(key, (0, 0.0))
            subs[key] = (n + 1, t + time.monotonic() - t0)
    memo: list = []
    read = [0]  # bytes of the whole-file remote read step 3 started

    def searched():
        """The one search of this qualify, shared by the exact-NZB and restore steps."""
        if not memo:
            memo.append(timed("search", _search, indexers, identity(row), _enough_for(row, identity(row), indexers), False,
                              int(row.get("season_wait") or 0)))
        return memo[0]

    pack_memo: list = []

    def pack_searched():
        """The season pack search of this qualify (one search, made only when no listing
        of the episode itself is the file)."""
        if not pack_memo:
            pack_memo.append(timed("search", _search_packs, indexers, identity(row)))
        return pack_memo[0]

    ahead = bool(row.get("ahead"))  # the runner's look-ahead: step 1 only, no read of the file, no import

    def note_attempt(streak: str) -> int:
        """Record this attempt for the row (when the client keeps such a record)."""
        if ahead and streak == "add":
            streak = "keep"  # a failed night counts once, at the offload itself
        noted.append(streak)
        fn = getattr(indexers, "note_attempt", None)
        return fn(name, streak) if fn else 0

    def fail(step: str, reason: str, **info) -> QualifyResult:
        steps[step] = {"ok": False, **info}
        back = getattr(indexers, "back_in", None) if reason.endswith("_unsure") else None
        return QualifyResult(False, [reason], fields, steps, read[0], back() if back else None)

    try:
        local_size = os.path.getsize(str(row.get("lib_path") or ""))
    except OSError:
        local_size = None  # the hash step reports it

    def scoped(rel):
        """What a strike is put on: a pack's listing is shared by every episode of the
        season, so it is struck for this row's episode only."""
        return pack_scope(rel, name) if via == "pack" else rel

    def bad_nzb(raw, rel=None):
        try:
            why = nzb_problem(raw, local_size)
        except ParseError:
            why = "unparsable"
        if why is None:
            return None
        if rel is not None:
            _strike(indexers, scoped(rel), why="nzb_bad")
        return fail("nzb", "nzb_bad", why=why, **pw_info)

    def refuted(step: str, reason: str, **info) -> QualifyResult:
        """The listing grabbed is shown not to be L, and is struck. A loose guess that was
        the last one left (the rest struck too) leaves the row where it was without loose
        candidates: no exact NZB, which the runner searches again in a week, not nightly.
        ``refuted`` keeps what showed it."""
        more = None
        if via == "loose" and memo:
            more = _find_loose(memo[0], name, identity(row), local_size,
                               is_bad=getattr(indexers, "is_bad", None))
        elif via == "pack" and pack_memo:
            more = _find_pack(pack_memo[0], name, identity(row), local_size,
                              is_bad=pack_is_bad(indexers, name))
        if more is not None and not more:
            return fail(step, "no_exact_nzb", refuted=reason, **info)
        return fail(step, reason, **info)

    # 1. exact NZB
    nzb_path = row.get("nzb_path")
    nzb_bytes = None
    own_link = None  # the listing our NZB was grabbed from this time
    via = None  # "loose" when the listing was not named like the local release
    grabbed = None  # and that listing itself
    pw_info: dict = {}  # listings struck or passed over before any import, and why
    peeked = ["unknown"]  # what the RAR peek said of the NZB now in hand
    grabs = [0]  # NZBs this qualify fetched (whatever became of them): at most MAX_GRABS
    # a chunk that stays wrong is checked against the articles themselves
    cfgs = [x for c in (stat_primary, stat_secondary) for x in getattr(c, "cfgs", (getattr(c, "cfg", None),))
            if isinstance(x, ProviderCfg)]
    plan = None  # what the PAR2 of the NZB in hand says of L

    def peek_cfg():
        return next((getattr(c, "cfg", None) for c in (stat_primary, stat_secondary)
                     if isinstance(getattr(c, "cfg", None), ProviderCfg)), None)

    def reject(why):
        """A listing struck or passed over: counted, and its word kept for the runner's log
        line (``struck_why``, each word once)."""
        pw_info[why] = pw_info.get(why, 0) + 1
        pw_info.setdefault("rejected", [])
        if len(pw_info["rejected"]) < MAX_REJECTED:
            pw_info["rejected"].append({"why": why})
        words = pw_info.setdefault("struck_why", [])
        if why not in words:
            words.append(why)

    def strike_upload(rel, raw, ttl=None, why=None):
        """The listing and the upload itself (by content, so a copy on another indexer is not
        grabbed and imported again) are struck."""
        if rel is not None:
            _strike(indexers, rel, ttl, why)
        _strike(indexers, _content_rel(content_key(raw)), ttl, why)

    def encrypted_nzb(raw, rel) -> bool:
        """Peek at the first RAR volume's first article: an encrypted set is struck and never
        sent to AltMount. Fails open ("unknown" imports as before)."""
        peeked[0] = rar_peek.peek(raw, peek_cfg())
        if peeked[0] != "encrypted":
            return False
        strike_upload(rel, raw, LOOSE_REFUTED_TTL_S, "passworded")
        reject("passworded")
        return True

    stat_ok: dict = {}  # content key -> the primary's answer for an NZB that had every article
    kept_get, kept_put = getattr(indexers, "kept_json", None), getattr(indexers, "keep_json", None)
    skipped: set = set()  # content keys whose STAT the nzb step left to run beside the read (a fresh mark)
    beside: list = []  # [thread, out]: that STAT, begun after the nzb step

    def mark_fresh(raw) -> bool:
        """The look-ahead's (or an earlier try's) full STAT found every article on this checker within STAT_KEEP_S."""
        m = kept_get(_stat_mark(raw, stat_primary)) if kept_get and kept_put and raw else None
        return isinstance(m, dict) and 0 <= clock() - float(m.get("t") or 0) < STAT_KEEP_S

    def mark_note(raw, res) -> None:
        if kept_put and kept_get and raw and res["total"] and not res["missing"]:  # a failed or partial STAT leaves none
            kept_put(_stat_mark(raw, stat_primary), {"t": clock(), "total": res["total"]})

    def stat_once(raw):
        os.makedirs(archive_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=archive_dir, prefix=".stat-", suffix=".nzb")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
            res = timed("stat", stat_primary, tmp)
            mark_note(raw, res)
            return res
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def missing_twice(raw):
        """Our own STAT on the primary provider, before AltMount is asked: the second answer
        when at least MISSING_STRIKE_FRACTION of the NZB's articles are missing twice running
        (one 430 is not enough), else None. A provider that cannot be asked fails open (None)."""
        if stat_primary is None:
            return None
        if not ahead and mark_fresh(raw):  # not waited for here: the full STAT runs beside the read, judged at step 4
            skipped.add(content_key(raw))
            return None
        try:
            res = stat_once(raw)
            if res["total"] and not res["missing"]:
                stat_ok[content_key(raw)] = res
                return None
            if res["total"] and res["missing"] / res["total"] < MISSING_STRIKE_FRACTION:
                return None
            res = stat_once(raw)  # the recheck
            if res["total"] and res["missing"] / res["total"] < MISSING_STRIKE_FRACTION:
                return None
            return res
        except Exception:  # noqa: BLE001  # an unreachable provider says nothing about the articles
            return None

    def gone_nzb(raw, rel) -> bool:
        """An NZB our primary provider is missing articles of (``missing_twice``) is struck,
        by listing and by content, and never sent to AltMount."""
        if missing_twice(raw) is None:
            return False
        strike_upload(rel, raw, why="missing_segments_primary")
        reject("missing_segments_primary")
        return True

    def unusable_nzb(raw, rel) -> bool:
        """Struck, and never imported: an upload struck before (on another indexer, say),
        articles missing on our provider, an encrypted RAR set."""
        is_bad = getattr(indexers, "is_bad", None)
        crel = _content_rel(content_key(raw))
        if is_bad and is_bad(crel):
            # the listing is struck for as long as the upload is, and for the same reason
            why = _bad_why(indexers, crel) or "known_bad"
            ttl_of = getattr(indexers, "bad_ttl", None)
            _strike(indexers, rel, ttl_of(crel) if ttl_of else None, why)
            reject(why)
            return True
        return gone_nzb(raw, rel) or encrypted_nzb(raw, rel)
    if ahead and not getattr(indexers, "has_room", lambda: True)():
        return fail("nzb", "nzb_unsure", why="reserve")  # the rest of the budget is for restores, swaps and the demotes
    try:
        if nzb_path and os.path.exists(nzb_path):
            nzb_bytes = read_archived(nzb_path)
            steps["nzb"] = {"ok": True, "reused": True}
            if (res := bad_nzb(nzb_bytes)) is not None:
                return res
            # a stored NZB gets our own STAT before AltMount too: an upload gone from the
            # primary is not sent (step 4 would refuse it anyway, after the import and the read).
            # It is struck by content and another upload is searched below, as for a row with no
            # NZB: the row answered missing_segments_primary every night for ever on its old one
            if gone_nzb(nzb_bytes, None):
                nzb_bytes = None
            else:
                note_attempt("reset")  # it has an NZB: nothing of the row's is failing here
        if nzb_bytes is None:
            fails = 0
            items = 0  # candidates that failed as items: no NZB behind the listing
            capped = False  # MAX_GRABS NZBs fetched and struck, with listings still untried
            bad = None  # why bad_nzb struck a listing: the answer when no listing after it is taken
            unproven = []  # why the PAR2 of a listing did not prove L: the next listing gets its turn
            try:
                found = searched()
            except IndexersUnavailable:
                note_attempt("keep")
                return fail("nzb", "nzb_unsure", why="indexers unavailable")
            except NewznabError:
                # every indexer answered with an error (a timeout, a 5xx, bad xml): their
                # trouble, not the row's, so "try later", not a failed qualify
                note_attempt("keep")
                return fail("nzb", "nzb_unsure", why="indexers failed")
            unsure = bool(getattr(found, "partial", False))  # an indexer was not asked
            others = unsure  # trouble that is not the row's
            grab_out = False  # a grab was refused (budget, rate limit, dropped site): a guess may be there
            only_fallback = bool(found) and all(getattr(r, "fallback", False) for r in found)
            # with only the episode search's title fallback found, none of it may be a restore
            # path (Release.fallback), so step 5 cannot pass on it: not worth a grab, an import
            # and a whole-file read
            exact = [] if only_fallback else list(_find_exact(found, name, local_size))
            if not exact and not only_fallback:
                # the id search (tvdb, imdb) lists what the indexer filed under the id; a listing
                # of the release itself may be filed under none. Ask by the release's own name
                # (searches only: the listings are the exact candidates when named like it)
                exact = timed("search", _named_listings, indexers, name, local_size)
            loose = [] if exact or only_fallback else _find_loose(
                found, name, identity(row), local_size, is_bad=getattr(indexers, "is_bad", None))
            if loose:
                via = "loose"
            packs: list = []
            pack_partial = False
            ident = identity(row)
            if not exact and not loose and ident["season"] is not None \
                    and ident["episode"] is not None:
                # no release of the episode itself is the file: a season pack may hold it
                try:
                    psearch = pack_searched()
                    pack_partial = bool(getattr(psearch, "partial", False))
                    packs = _find_pack(psearch, name, ident, local_size,
                                       is_bad=pack_is_bad(indexers, name))
                    if getattr(psearch, "partial", False):
                        unsure = others = True  # an indexer was not asked about packs
                except NewznabError:
                    unsure = others = True  # an indexer could not be asked
                if packs:
                    via = "pack"
            if only_fallback and not packs:
                # the row is where it was without the fallback
                note_attempt("keep" if unsure else "reset")
                if unsure:
                    return fail("nzb", "nzb_unsure")
                return fail("nzb", "no_exact_nzb", why="found by a title search only")
            pool = exact or loose or packs
            cands = [r for r in pool if not getattr(r, "passworded", False)]
            for _ in range(len(pool) - len(cands)):
                reject("passworded")  # the indexer says so: never grabbed
            for rel in cands:
                if grabs[0] >= MAX_GRABS:
                    capped = True
                    break
                try:
                    if via == "pack" and getattr(indexers, "fetch_nzb_ids", None):
                        # the pack is the same for every episode of the season: the client
                        # keeps it, so the next row grabs nothing
                        nzb_bytes = timed("fetch", indexers.fetch_nzb_ids, rel)[1]
                    else:
                        nzb_bytes = timed("fetch", indexers.fetch_nzb, rel)
                    grabs[0] += 1  # only a fetched NZB counts: a struck listing costs no grab
                    if via == "pack":
                        try:
                            sub = episode_nzb(nzb_bytes, ident["season"], ident["episode"],
                                              local_name=name, air_date=ident.get("air_date"),
                                              absolute=ident.get("absolute"),
                                              alt_numbers=ident.get("alt_numbers") or (),
                                              span=ident.get("span") or 0)
                        except ParseError:
                            sub = None
                        if sub is None:
                            # no file of the episode in it: struck, so it is not grabbed again
                            _strike(indexers, pack_scope(rel, name), why="pack_lacks_episode")
                            nzb_bytes = None
                            others = True
                            continue
                        nzb_bytes = sub
                    if (res := bad_nzb(nzb_bytes, rel)) is not None:  # the size check first
                        bad = res.steps["nzb"]["why"]  # struck: the next listing gets its turn tonight, as below
                        reject("nzb_bad")
                        nzb_bytes = None
                        continue
                    # a pack's checks are of the episode's files: struck for this episode only
                    if unusable_nzb(nzb_bytes, scoped(rel)):
                        nzb_bytes = None
                        continue
                    if par2 and not full_read and cfgs and local_size is not None:  # no proof, no import
                        usenet = UsenetFile(nzb_bytes, cfgs[0], local_size, alts=cfgs[1:], gives_way=True)
                        try:
                            plan = timed("par2", par2_plan, usenet, str(row["lib_path"]), local_size,
                                         indexers, content_key(nzb_bytes))
                        except Par2Skip as e:
                            unproven.append(str(e))
                            nzb_bytes = None
                            if _outage(str(e)):
                                break  # no listing can be read now: the grabs are kept
                            continue
                        except OSError as e:
                            return fail("hash", "local_unreadable", error=type(e).__name__)
                        finally:
                            usenet.close()
                    own_link = rel.link
                    grabbed = rel
                    break
                except GrabBudgetSpent:
                    unsure = others = grab_out = True
                    continue
                except BadRelease:
                    unsure = True  # known to have no NZB: no grab was spent, so no failed try
                    items += 1
                    reject(_bad_why(indexers, rel) or "known_bad")  # passed over, and why
                    continue
                except NotNzb:
                    # one page that is no NZB may be the indexer's maintenance page: not the
                    # row's fault until the strike confirms on a second night
                    unsure = True
                    if indexers.is_bad(rel):
                        items += 1
                    else:
                        others = True
                    fails += 1
                    if fails >= MAX_FAILED_GRABS:
                        break
                except ItemFailed:
                    unsure = True
                    items += 1
                    fails += 1
                    if fails >= MAX_FAILED_GRABS:
                        break
                except NewznabError as e:
                    unsure = others = True
                    grab_out = grab_out or isinstance(e, (RateLimited, IndexerDropped))
                    fails += 1
                    if fails >= MAX_FAILED_GRABS:
                        break
            if nzb_bytes is None:
                if unproven:
                    note_attempt("reset")
                    return fail("hash", "par2_unproven", path="full", tried=len(unproven), partial=others,
                                why=unproven[-1] if _outage(unproven[-1]) else
                                next((w for w in unproven if "provider" not in w), unproven[0]))
                if capped:
                    # listings are left that were not tried: not a miss (which waits a week,
                    # long enough for the strikes to expire and the same ones to be fetched
                    # again). The next night the struck ones cost no grab and the rest get theirs
                    note_attempt("reset")
                    return fail("nzb", "nzb_unsure", why="grab_cap", grabs=grabs[0], **pw_info)
                if bad is not None:
                    note_attempt("reset")
                    # a listing whose NZB did not come (fails) was not read either
                    return fail("nzb", "nzb_bad", why=bad, partial=others or fails > 0, **pw_info)
                if grab_out and via in ("loose", "pack"):
                    # a guess that could not be grabbed (the background's reserve is spent every day) is no
                    # proof that nothing exact exists: not the 7-day miss
                    note_attempt("keep")
                    return fail("nzb", "nzb_unsure", why="grab_budget", **pw_info)
                if via in ("loose", "pack") and not getattr(found, "partial", False) \
                        and not (via == "pack" and pack_partial):
                    # a complete search and no listing named like the release: without loose
                    # candidates this row is no_exact_nzb, searched again in a week. A guess
                    # not grabbed tonight (a spent grab budget, an indexer error, no NZB behind
                    # it) does not make it unsure (which holds the indexers for every row) nor
                    # count as the row's own failing nights
                    note_attempt("reset")
                    return fail("nzb", "no_exact_nzb", why="loose candidates not grabbed",
                                candidates=len(loose) + len(packs), **pw_info)
                if unsure and items and not others:
                    # every candidate failed as an item: the row's own trouble. A few nights
                    # of it and the release is called gone, so the row is not retried for ever
                    n = note_attempt("add")
                    if n >= GRAB_FAILED_NIGHTS:
                        note_attempt("reset")
                        return fail("nzb", "no_exact_nzb", why="grab_failed", nights=n, **pw_info)
                    return fail("nzb", "nzb_unsure", why="grab_failed", nights=n, **pw_info)
                note_attempt("keep" if unsure else "reset")
                # "not on any indexer" only after a complete search; else try again later
                return fail("nzb", "nzb_unsure" if unsure else "no_exact_nzb", **pw_info)
            note_attempt("reset")
            nzb_path = archive_nzb(nzb_bytes, archive_dir, name)
            steps["nzb"] = {"ok": True, "reused": False, **({"via": via} if via else {}), **pw_info,
                              "peek": peeked[0]}
    except _ERRORS as e:
        return fail("nzb", "nzb_error", error=type(e).__name__)
    fields["nzb_path"] = nzb_path
    lap("nzb")
    if ahead:  # the NZB is found, kept, its plan made and its articles there; the whole-file proof comes at the offload
        return QualifyResult(True, [], fields, steps, 0)
    if stat_primary is not None and nzb_bytes and content_key(nzb_bytes) in skipped \
            and content_key(nzb_bytes) not in stat_ok:
        out: dict = {}

        def run_beside():
            try:
                out["res"] = stat_primary(nzb_path)
                mark_note(nzb_bytes, out["res"])
            except BaseException as e:  # noqa: BLE001  # judged at step 4, as a STAT there would be
                out["err"] = e
        t = threading.Thread(target=run_beside, daemon=True)
        t.start()
        beside.append((t, out))

    # 2. import: one NZB, one import. A failed import is not followed by another tonight.
    pacing.give_way()
    try:
        remote_path = importer.import_nzb(nzb_bytes, name, want_size=local_size)
    except (ImportFailed, ImportTimeout, AltMountAuthError) as e:
        word = e.reason if isinstance(e, ImportFailed) else None
        tell = {"peek": peeked[0], **({"import_fail": word} if word else {})}
        if via in ("loose", "pack") and grabbed is not None and not isinstance(e, AltMountAuthError):
            # a guess AltMount cannot import (a passworded or broken set, no media file in
            # it): struck, so it is not grabbed and imported again every night
            _strike(indexers, scoped(grabbed), why="import_failed")
            return refuted("import", "import_failed", error=type(e).__name__, via=via,
                           struck=True, **tell)
        if isinstance(e, ImportFailed) and grabbed is not None:
            # AltMount failed an exact upload our own checks passed (the size, our STAT on
            # the primary, the password flag and the RAR peek). AltMount-only evidence is not
            # proof the release is bad, whatever word its message gives: nothing is struck
            # and nothing else is imported tonight. The runner keeps the upload's content key
            # and, unless the night turns out to be an AltMount incident (failures on several
            # rows), records one doubt for it when the night is over; a doubt on a second
            # night strikes the upload (doubt_uploads) and the next listing gets its turn.
            return fail("import", "altmount_suspect", why="altmount failed, our checks passed",
                        altmount_suspect=True, upload=content_key(nzb_bytes),
                        stat_clean=content_key(nzb_bytes) in stat_ok,
                        error=type(e).__name__, **tell)
        return fail("import", "import_failed", error=type(e).__name__, **tell)
    except (AltMountError, OSError) as e:
        # AltMount did not answer (connection refused, a 5xx, bad json, mid-restart): its
        # trouble, not the release's, so "try later", not a failed qualify
        return fail("import", "import_unsure", why="altmount unreachable", error=type(e).__name__)
    except _ERRORS as e:
        return fail("import", "import_failed", error=type(e).__name__)
    steps["import"] = {"ok": True}
    lap("import")
    fields["remote_path"] = remote_path
    # a listing shown not to be L is struck: the next qualify tries the next candidate. A
    # loose guess stays struck longer, its NZB would fail the same way
    refuted_ttl = LOOSE_REFUTED_TTL_S if via in ("loose", "pack") else None

    # 2a. a remote copy of another size is not L. One HEAD tells, before the search of 2b
    # and before step 3 spends the read budget, the night's byte cap and whole-file reads
    lib_path = row.get("lib_path")
    if lib_path:
        try:
            remote_size = reader.size(remote_path)
        except _ERRORS:
            remote_size = None  # step 3 asks again and reports it
        lsize = local_size_of(lib_path)
        if remote_size is not None and lsize >= 0 and remote_size != lsize:
            info = {"chunks": 0, "rereads": 0, "fixed": 0, "first_bad": None,
                    "zero_filled": False, **({"via": via} if via else {})}
            if grabbed is not None:
                _strike(indexers, scoped(grabbed), refuted_ttl, "hash_mismatch")
                info["struck"] = True
            return refuted("hash", "hash_mismatch", kind="size", remote_size=remote_size,
                           local_size=lsize, **info)

    # 2b. step 3 reads L in full, and the whole upload when its PAR2 cannot prove it (that
    # read costs the night's byte budget): first make sure the indexers can answer step 5.
    # With a stored NZB step 1 searched nothing, so the first search of this qualify would
    # come after the read. It is memoized: step 5 reuses it.
    try:
        found = searched()
    except IndexersUnavailable:
        return fail("restore", "restore_check_unsure", why="indexers unavailable")
    except NewznabError:
        return fail("restore", "restore_check_unsure", why="indexers failed")
    except _ERRORS as e:
        return fail("restore", "restore_check_failed", error=type(e).__name__)
    if found and all(getattr(r, "fallback", False) for r in found):
        # a stored NZB, and only the title fallback found anything: no restore path can be
        # among it (Release.fallback), so the whole-file read would be spent for nothing,
        # unless a season pack of the episode could be one (a show kept as packs has no
        # listing of the episode itself)
        pid = identity(row)
        has_pack = False
        if pid["season"] is not None and pid["episode"] is not None:
            try:
                pk = pack_searched()
                has_pack = bool(_find_pack(pk, name, pid, local_size,
                                           is_bad=pack_is_bad(indexers, name)))
                if not has_pack and getattr(pk, "partial", False):
                    # an indexer was not asked: that is not a "no restore path"
                    return fail("restore", "restore_check_unsure", why="indexers failed")
            except IndexersUnavailable:
                return fail("restore", "restore_check_unsure", why="indexers unavailable")
            except NewznabError:
                return fail("restore", "restore_check_unsure", why="indexers failed")
            except _ERRORS as e:
                return fail("restore", "restore_check_failed", error=type(e).__name__)
        if not has_pack:
            return fail("restore", "no_restore_path", count=0, why="found by a title search only")

    # 2c. a picture class that is open only as three copies of the same bytes (classgate "twins"): ours and two more,
    # each whole on every provider. Before the read, which is for nothing without them
    if row.get("need_twins"):
        unsure, more, left = {}, [], row["need_twins"]()  # the NZB downloads left of the top-ups' own day limit
        stats = [s for s in (stat_primary, stat_secondary) if s is not None]
        g0 = getattr(indexers, "grabs", 0)
        try:
            own = whole_copy(nzb_bytes, stats, archive_dir, row.get("size"))
            if own is None or left <= 0:
                unsure["grab budget" if left <= 0 else "two providers must answer"] = ""
            elif own:
                more = find_twins(
                    found, name, nzb_segment_ids(nzb_bytes), str(lib_path), indexers=indexers, importer=importer, reader=reader,
                    verify=lambda raw: whole_copy(raw, stats, archive_dir, row.get("size")), grabs=min(left, 2 * TWIN_GRABS), own_link=own_link,
                    uses_path=uses_path, want=2, unsure=unsure)
                if getattr(found, "partial", False):
                    unsure["a search site was not asked"] = ""
            fields.update(twin_fields([(t["remote_path"], None) for t in more]))  # named first: a fail drops the imports
            fields.update(twin_fields([(t["remote_path"], archive_nzb(t["nzb"], archive_dir, t["title"])) for t in more]))
        except (IndexersUnavailable, *_ERRORS) as e:
            return fail("copies", "copies_unsure", error=type(e).__name__)
        finally:
            row["need_twins"](getattr(indexers, "grabs", 0) - g0)
        lap("copies")
        if len(more) < 2:
            return fail("copies", "copies_unsure" if unsure else "few_identical_copies", found=len(more),
                        **({"why": next(iter(unsure)), "upload": unsure.get("altmount_suspect", "")} if unsure else {}))

    # 3. the local file read in full, the remote copy proven by its PAR2 or read in full
    if not lib_path:
        return fail("hash", "no_lib_path")
    usenet = UsenetFile(nzb_bytes, cfgs[0], local_size_of(lib_path), alts=cfgs[1:], gives_way=True) if cfgs and nzb_bytes else None
    path, why, local, only = "full", None, None, None
    providers = present((("secondary", stat_secondary), ("primary", stat_primary)))
    dead_providers: dict = {}

    def verify(raw: bytes):
        mark = _stat_mark(raw, stat_primary) if kept_get and kept_put and raw and stat_primary is not None else None
        m = kept_get(mark) if mark else None
        if isinstance(m, dict) and m.get("total") and 0 <= clock() - float(m.get("t") or 0) < RESTORE_REUSE_S:
            return True  # a full STAT found every article of this candidate a few hours ago
        ok = _stat_ok(raw, providers, archive_dir, dead_providers)
        if ok and mark:  # kept, so that a cut search tomorrow night need not repeat it
            kept_put(mark, {"t": clock(), "total": len(nzb_segment_ids(raw))})
        return ok

    def cut_note(what, n):
        """One line when the same row is cut for the CUT_NIGHTS-th time (the morning look finds it)."""
        if not (kept_get and kept_put and row.get("id")):
            return
        key = hashlib.sha256(f"cut|{row['id']}".encode()).hexdigest()
        m = kept_get(key)
        k = (m["n"] if isinstance(m, dict) and 0 <= clock() - float(m.get("t") or 0) < 14 * 86400 else 0) + 1
        kept_put(key, {"n": k, "t": clock()})
        if k == CUT_NIGHTS:
            logging.getLogger(__name__).warning(
                "qualify %s: cut %d times by the time limit (%s, %d articles); a slower provider or a smaller file is needed",
                str(row["id"])[:8], k, what, n)

    early: list = []  # the score of the restore search that ran beside the own-file read
    cut = [False]  # the search was cut short by quit/stop: its answer is not used
    cand_n = [0]  # articles of the largest candidate the early search has begun to check
    try:
        if not par2:
            why = "switched off"
        elif usenet is None:
            why = "no nzb or provider"
        elif not plan:
            try:
                plan = par2_plan(usenet, str(lib_path), local_size_of(lib_path), indexers, content_key(nzb_bytes))
            except Par2Skip as e:
                why = str(e)
            except OSError as e:
                return fail("hash", "local_unreadable", error=type(e).__name__)
        lap("par2")
        if not plan and not full_read:  # before L is read: no proof, no download
            return fail("hash", "par2_unproven", path="full", why=why)
        if plan:
            # step 5's search and scoring (reads and writes nothing of ours) runs beside the read
            # of L: a check that passes then waits for the rest of it, not all of it. Writes stay
            # in step 5, after hash and stat.
            quit_ev = threading.Event()

            def early_verify(raw):
                if quit_ev.is_set() or (stop is not None and stop()):
                    cut[0] = True
                    return None
                try:
                    cand_n[0] = max(cand_n[0], len(nzb_segment_ids(raw)))  # the wait scales with what it is checking now
                except ParseError:
                    pass
                return verify(raw)

            def early_run():
                t0 = time.monotonic()
                try:
                    with (_background(row, indexers) or nullcontext)():  # the flag is this thread's own
                        early.append(score_with_packs(row, indexers, nzb_segment_ids(nzb_bytes), stop_at=1,
                                                      found=searched(), verify=early_verify,
                                                      pack_search=pack_searched))
                except Exception as e:  # noqa: BLE001  # step 5 asks again, and its answer counts
                    logging.getLogger(__name__).info("restore search beside the read failed: %s", type(e).__name__)
                subs["restore_bg"] = (1, time.monotonic() - t0)
            t = threading.Thread(target=early_run, daemon=True, name="restore-early")
            t.start()
            bg[:] = [t, quit_ev]
            try:
                try:  # opened only now that a read is certain; whatever it does never changes the verdict
                    sink = row["prescan"]() if row.get("prescan") else None
                except Exception:  # noqa: BLE001
                    sink = None
                local, verdict = hash_local_par2(str(lib_path), local_size_of(lib_path), plan, stop,
                                                 **({"sink": sink} if sink else {}))
            except OSError as e:
                return fail("hash", "local_unreadable", error=type(e).__name__)
            lap("read")
            if sink is not None and verdict != "ok":
                sink.done = False  # a read that did not prove the file is not the offload's scan
            if verdict != "ok" and plan.get("kept_as") and kept_put:
                kept_put(plan["kept_as"], {})  # a plan that did not prove the file is made again next time
            fields["sha256"] = local
            if verdict == "mismatch":
                # L differs from what the PAR2 describes: L may be the damaged one (a zero-filled
                # hole), which only the full read tells apart from a bad upload
                path, why = plan["kind"], "par2 mismatch"
            elif verdict == "ok":
                path = plan["kind"]
                only = sample_offsets(row.get("id") or name, local_size_of(lib_path), PAR2_SAMPLE_CHUNK)
            else:
                why = verdict
            if verdict != "ok" and not full_read:  # a mismatch is not struck: L may be the damaged one
                return fail("hash", "par2_unproven", path=plan["kind"], why=why,
                            kind="mismatch" if verdict == "mismatch" else "unproven")
        if only is None:
            # only here is the whole upload read back: a row its PAR2 proves takes nothing from
            # the rolling cap on background whole-file reads, and no download counts for it
            if reads is not None and not reads.take():
                return fail("hash", "hash_unsure", kind="read_budget")
            read[0] = max(0, local_size or 0)
        if local is None:
            try:
                local = sha256_file(str(lib_path), stop)
            except OSError as e:
                return fail("hash", "local_unreadable", error=type(e).__name__)
            fields["sha256"] = local
        cmp = compare_remote(reader, remote_path, str(lib_path), only=only,
                             chunk=PAR2_SAMPLE_CHUNK if only is not None else None,
                             usenet=usenet.read if usenet else None, halt=stop)
    except Stopping:  # nothing is struck or recorded: the runner defers the row
        return fail("hash", "stopped")
    except _ERRORS as e:
        return fail("hash", "read_failed", error=type(e).__name__)
    finally:
        if usenet:
            usenet.close()
    info = {k: cmp[k] for k in ("chunks", "rereads", "fixed", "first_bad", "zero_filled")}
    info["path"] = path
    if why:
        info["why"] = why
    if via:
        info["via"] = via
    if cmp.get("read_faults"):
        info["read_faults"] = cmp["read_faults"]
    if cmp.get("usenet_why"):
        info["usenet_why"] = cmp["usenet_why"]
    if cmp["result"] == "unstable":
        # different wrong bytes on every read: the read path is flaky tonight, which
        # proves nothing about the copy. Not tonight, and nothing is recorded.
        return fail("hash", "hash_unsure", **info)
    if cmp["result"] == "read_fault":
        # the articles are L's bytes, but AltMount kept serving others: its fault, not the
        # copy's. Not tonight; the runner raises an alert.
        return fail("hash", "hash_unsure", kind="read_fault", usenet=cmp["usenet"], **info)
    if cmp["result"] == "local_damaged":
        # L is the damaged copy (zeroed where the upload holds data): no listing is to
        # blame and none is struck. Offloading would keep the damage; the runner raises one
        # alert and leaves the row alone until L changes.
        return fail("hash", "local_damaged", kind="local_damaged",
                    **({"usenet": cmp["usenet"]} if cmp.get("usenet") else {}), **info)
    if cmp["result"] != "ok":
        # the same wrong bytes on every read, or another size: this upload is not L. Its
        # listing is struck, so the next qualify grabs the next exact listing instead of
        # reading this one in full every night. With none left, the grab-failed nights run
        # out to no_exact_nzb; the strike lapses after BAD_TTL_S and the listing is tried again.
        if grabbed is not None:
            _strike(indexers, scoped(grabbed), refuted_ttl, "hash_mismatch")
            info["struck"] = True
        return refuted("hash", "hash_mismatch", kind=cmp["result"],
                       remote_size=cmp["remote_size"], local_size=cmp["local_size"],
                       **({"usenet": cmp["usenet"]} if cmp.get("usenet") else {}), **info)
    steps["hash"] = {"ok": True, **info}
    lap("hash")
    if bg:  # before step 4: its STATs and the search's share the providers' links
        t_wait = time.monotonic()
        while bg[0].is_alive() and time.monotonic() - t_wait < max(RESTORE_WAIT_S, cand_n[0] / STAT_RATE):
            bg[0].join(0.1)
        if bg[0].is_alive():  # a safety condition stays, but the disk's worker does not wait on it for an hour
            bg[1].set()  # no next candidate; the one being checked ends by its own round limit and keeps its mark
            cut_note("restore search", cand_n[0])
            bg.clear()  # not joined again: it ends by itself at its next candidate or round limit (daemon thread)
            lap("restore")
            return fail("restore", "restore_check_unsure", why="restore search slow")
        lap("restore")  # the wait; step 5 below adds only its own work

    # 4. every segment on Usenet (two providers count as one, nntp_stat.Checker)
    for label, fn in present((("secondary", stat_secondary), ("primary", stat_primary))):
        try:
            # the primary already counted this very NZB before the import: not asked again
            res = (stat_ok.get(content_key(nzb_bytes)) if label == "primary" and nzb_bytes else None)
            if res is None and label == "primary" and beside:  # the full STAT begun beside the read: in before this is judged
                beside[0][0].join()
                if "err" in beside[0][1]:
                    raise beside[0][1]["err"]
                res = beside[0][1]["res"]
            res = res or fn(nzb_path)
        except NntpUnavailable as e:
            if e.kind == "busy":  # no link came free (the shared budget is full): not the provider's fault
                if ROUND_LIMIT in str(e):
                    cut_note(f"{label} STAT", len(nzb_segment_ids(nzb_bytes)) if nzb_bytes else 0)
                return fail(f"stat_{label}", "stat_unsure", kind="busy")  # "_unsure": not tonight, nothing recorded
            return fail(f"stat_{label}", f"stat_unavailable_{label}", kind=e.kind)
        except _ERRORS as e:
            return fail(f"stat_{label}", f"stat_unavailable_{label}", kind=type(e).__name__)
        again = None
        if label == "primary" and nzb_bytes and content_key(nzb_bytes) in skipped and res["total"] and res["missing"]:
            try:  # as the nzb step does: one miss is not enough, the full STAT is asked once more
                again = fn(nzb_path)
            except (NntpUnavailable, *_ERRORS):
                again = None
            if again is not None and again["total"] and not again["missing"]:
                res, again = again, None  # the second answer is complete: the first was a blip
        info = {"total": res["total"], "missing": res["missing"]}
        if res["missing"] or res["total"] == 0:
            if label == "primary" and nzb_bytes and content_key(nzb_bytes) in skipped and res["missing"]:
                # the nzb step went on on a fresh mark and the articles are gone now: the mark ends and the
                # upload is struck as gone_nzb strikes it, so the next listing gets its turn
                if kept_put:
                    kept_put(_stat_mark(nzb_bytes, stat_primary), {"t": 0, "total": 0})
                if again is not None and again["total"] and again["missing"] / again["total"] >= MISSING_STRIKE_FRACTION \
                        and res["missing"] / res["total"] >= MISSING_STRIKE_FRACTION:
                    strike_upload(scoped(grabbed) if grabbed is not None else None, nzb_bytes, why="missing_segments_primary")
            return fail(f"stat_{label}", f"missing_segments_{label}", **info)
        steps[f"stat_{label}"] = {"ok": True, **info}
    now = clock()
    fields["last_check_ts"] = now
    fields["last_stat_ok_ts"] = now
    lap("stat")

    fields.update({**twin_fields([]), **fields})  # set in step 6, or already in 2c

    # 5. restore path: a different upload, checked on every provider like nzb_path
    fields["nzb_path2"] = None  # a stored one belongs to the release that was; set again below
    try:
        found = searched()
    except IndexersUnavailable:
        return fail("restore", "restore_check_unsure", why="indexers unavailable")
    except NewznabError:  # every indexer errored: not the row's trouble
        return fail("restore", "restore_check_unsure", why="indexers failed")
    except _ERRORS as e:
        return fail("restore", "restore_check_failed", error=type(e).__name__)
    try:
        sc = early[0] if early and not cut[0] else None
        # an unsure answer may only mean the read kept the links busy: ask again, now that nothing else runs
        if sc is None or (sc["unsure"] and not sc["count"]):
            dead_providers.clear()
            sc = score_with_packs(row, indexers, nzb_segment_ids(nzb_bytes), stop_at=1, found=found,
                                  verify=verify, pack_search=pack_searched)
    except IndexersUnavailable:
        return fail("restore", "restore_check_unsure", why="indexers unavailable")
    except NewznabError:  # an indexer could not be asked about the packs: not a "no"
        return fail("restore", "restore_check_unsure", why="indexers failed")
    except _ERRORS as e:
        return fail("restore", "restore_check_failed", error=type(e).__name__)
    if sc["count"] or not sc["unsure"]:  # an unchecked 0 is not a score
        fields["restore_score"] = sc["count"]
    fields["restore_note"] = sc["note"]
    if sc["partial"]:
        return fail("restore", "restore_check_unsure", count=sc["count"])  # unsure is a fail
    if sc["count"] < 1:
        fields["nzb_path2"] = None
        if sc["unsure"]:
            return fail("restore", "restore_check_unsure", count=0)
        return fail("restore", "no_restore_path", count=0, below_floor=sc["below_floor"])
    cand = sc.get("candidate")
    if cand:  # kept beside the primary's NZB: weekly STATs it instead of grabbing again
        try:
            path2 = archive_nzb(cand["nzb"], archive_dir, cand["title"])
        except OSError as e:
            return fail("restore", "restore_archive_failed", error=type(e).__name__)
        try:
            same = path2 == nzb_path or not nzb_segment_ids(read_archived(path2)).isdisjoint(
                nzb_segment_ids(nzb_bytes))
        except _ERRORS as e:  # the archived copy cannot be read back
            return fail("restore", "restore_check_failed", error=type(e).__name__)
        if same:
            fields["restore_note"] = "restore NZB is the same upload"
            fields["restore_score"] = 0
            return fail("restore", "no_restore_path", count=0)
        fields["nzb_path2"] = path2
    steps["restore"] = {"ok": True, "count": sc["count"], "best": sc["best"],
                        "downgrade": sc["downgrade"]}
    lap("restore")

    if nzb_path != row.get("nzb_path"):
        # no row names it yet and step 1's stamp may be over an hour old (a long read): stamped
        # again, and written again when the orphan cleanup took it meanwhile
        try:
            archive_nzb(nzb_bytes, archive_dir, name)
        except OSError as e:
            return fail("nzb", "nzb_error", error=type(e).__name__)

    # 6. a twin: the same bytes on a second upload, for a promote to switch to when the
    # first fails mid-stream. Best effort, and last, so it only spends the grabs the
    # required steps left: a file without one still qualifies.
    try:
        twin = None if fields["twin_remote_path"] else find_twin(searched(), name, nzb_segment_ids(nzb_bytes), str(lib_path),
                         indexers=indexers, importer=importer, reader=reader,
                         verify=lambda raw: _stat_ok(raw, providers, archive_dir, {}) and spot_ok(raw, cfgs, pool=True),
                         own_link=own_link, uses_path=uses_path)
    except (IndexersUnavailable, *_ERRORS):
        twin = None
    if twin:
        try:
            tpath = archive_nzb(twin["nzb"], archive_dir, twin["title"])
        except OSError:
            tpath = None
        if tpath and tpath != nzb_path:
            fields["twin_nzb_path"], fields["twin_remote_path"] = tpath, twin["remote_path"]
        elif twin["remote_path"] != fields.get("remote_path"):  # no row will name it: not left in AltMount
            _drop_import(importer, twin["remote_path"], uses_path)
    steps["twin"] = {"ok": True, "found": bool(fields["twin_remote_path"])}
    lap("twin")
    return QualifyResult(True, [], fields, steps, read[0])


def oldest_first(rows, indexers) -> list:
    """``rows`` ordered by the time of their last qualify attempt, oldest (or never) first,
    so a spent budget does not starve the same rows night after night."""
    info = getattr(indexers, "attempt_info", None)
    if info is None:
        return list(rows)
    return sorted(rows, key=lambda r: info(release_name_of(r))[0])
