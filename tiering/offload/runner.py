"""The offload runner: one long-running process that applies the hot set.

See tiering/OFFLOAD_DESIGN.md, "Runner". Every pass reads Plex and the tierfs
events, computes the hot set, then promotes what is wanted at once and demotes
what is idle, only inside the night window.

  python -m offload.runner --once     one pass, then exit (cron, testing)
  python -m offload.runner            loop, one pass every 60 s
  python -m offload.runner restub     rebuild lost stubs from the remote (see restub.py)

Dry run unless TIERING_APPLY=1: every planned action is logged and nothing
that changes a file is called.

state.py, ops.py and qualify.py are not imported at module level. They are
reached through a `Deps` object (see `load_deps`), so tests can inject fakes.
"""
from __future__ import annotations

import collections
import base64
import contextlib
import fcntl
import importlib
import inspect
import json
import logging
import os
import shutil
import signal
import stat as stat_mod
import sys
import threading
import types
import time
import traceback
from collections import deque
import dataclasses
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

from . import alerting, backups, bgreads, classgate, copied, escalate, fmtwatch, hotset, needs, newznab, ops, paths, plex_watch, plexdone, stitch, subkeep, torrent, windows
from . import nntp_stat, pacing, pagestart, soundprint
from .redownload import ASKED_TTL, held, still_asked, waiting
from .state import twin_pairs, twins, twins_raw

log = logging.getLogger("tiering.runner")

DAY = 86400.0
GB = 10**9
PASS_INTERVAL = 60.0
RETRY_DELAY = 300.0
# Test setups hand the running service rows to offload (no runner pause, no second runner):
# REQ_DIR/<name>.json {"rows": [ids], "until": epoch}; the answer is <name>.result.json {"rows": {id: {state, why, ts}}}.
REQ_DIR = "/state/offload-requests"
REQ_FINAL = ("done", "failed", "refused", "expired")
REQ_REG_MAX_AGE = 36 * 3600.0  # a request runs register itself when the last good one is older than this
ACTIVE_STATES = ("offloaded", "promoting", "offloading")  # rows a promote can act on
LINK_STEP = 2  # the offload step that hardlinks L to the stub
PRELINK_FAILS_MAX = 3  # pre-link demote failures that stop a night
PUNCH_STEP = 6  # ops.OFFLOAD_PUNCH_STEP: an offload before this step still has a whole stub
STUCK_AFTER = 3 * 3600.0  # a promote running this long is reported as stuck
REGISTER_LEAD = 3600.0  # register this long before the demote window opens
REGISTER_RETRY = 600.0  # a register an arr or Plex did not answer is tried again this much later
REGISTER_TRIES = 4  # tries a night for that case; the alert goes out when the last one fails
UNSURE_RETRY = 2700.0  # a demote the indexers or AltMount could not answer for (nzb_/import_unsure) is tried again this much later
# Rows whose exact upload AltMount failed to import in one night (our own checks passed)
# before the night counts as an AltMount incident: one alert, and no doubt is recorded for
# any of those uploads (qualify.doubt_uploads), as a failure then says nothing of a release.
SUSPECT_ALERT_ROWS = 3
WORN_STOP_ROWS = 3  # this many offloaded files that lost a piece in one night stop its demotes: one or two is articles expiring, more is a provider or AltMount in trouble
UNSURE_TRIES = 3  # qualify tries a night for that case, so one indexer blip does not cost the night
PROTECTED_COLUMNS = ("id", "state", "created_ts", "updated_ts", "lib_path")
REGISTER_BAD_FRAC = 0.05  # missing_local + ambiguous over this share of listed fails register (on_pool is not counted)
RESTORED_NOTE = "restored from the restore path"  # ops.RESTORED_NOTE
# ops.UNOBTAINABLE_REASONS: a promote that ends failed with one of these cannot get the exact remote copy
BUSY_PREFIX = "busy:"  # ops._BUSY: another operation holds the id's lock
BUSY_ALERT_S = 6 * 3600  # a lock held this long (a hung restore elsewhere) is worth one alert
SWAP_STUCK_ALERT_S = 3600  # a swap its journal can neither finish nor undo for this long is worth one alert (one in flight
# holds its lock and counts as stuck for its minutes)
BUSY_GAP_S = 3600  # a busy result this long after the last one starts a new spell (passes run every few minutes)
UNOBTAINABLE = {"chunk mismatch": "chunk mismatch on every copy",
                "remote permanently short": "remote permanently short on every copy",
                "remote unreadable": "remote unreadable on every copy"}
LOCAL_OPEN = "the local file is open; deferred"  # == substitute.LOCAL_OPEN (a test holds them equal)
READS_SPENT = "the cap on whole-file background reads is spent; deferred"  # == substitute.READS_SPENT
STOPPED = "the runner is stopping; deferred"  # == substitute.STOPPED
UNDECIDED = "zeros nobody can settle; the row stays offloaded"  # == ops.REASON_UNDECIDED
RESTORE_MISS_DAYS = 7.0  # a row qualify refused with no_restore_path (no second upload, no pack) is qualified again after this long: each try costs minutes of searches
PAR2_MISS_DAYS = 7.0  # a row qualify refused with par2_unproven is qualified again after this long or when its file changed: the same PAR2 says the same of the same file every night
PAR2_PROOF = 2  # raised when the proof learns to read more posts: rows an older one refused are asked again at once
BREAK_WATCH_TTL = 60.0  # the answer of Plex about sessions is kept this long (the daily break only)
BREAK_WATCH_WAIT = 5.0  # and waited for this long: no answer counts as somebody watching
EXACT_NAME_TTL = 3600.0  # a looked-up release name, the arr's movie list and the kept torrents' names are read again after this
TWIN_TORRENTS = "/state/reach-scan/twin-torrents"  # the reach scan's kept .torrent files (names read only)
SIZE_NAMES = "/state/reach-scan/srrdb-names.json"  # {row: {"size", "names"}}: what a release database calls a file of exactly this size, only names that fit the title (written by a job)
NAMES_FROM = datetime(2027, 1, 1, 1, tzinfo=timezone.utc).timestamp()  # misses from before the fixed search (version 100) count for nothing (_load_persisted)
EXACT_NAMES = 3  # names tried for one movie in a night (_qualify_named)
EXACT_NIGHTLY = 400  # whole movies the report does not call as-is that a night's gate admits to the live check, largest first (Runner._exact_admit)
AHEAD_BRAKE = 6  # refusals in a row for missing articles only: the provider is in trouble, not the files
AHEAD_FILES = 450  # files in line the look-ahead works on: a night's tries (about a minute each, the cap and the pace allow ~8 h of them)
AHEAD_TTL = 2 * DAY  # a verdict ahead is worked again after this (the search answers are kept 6 days, the NZBs 30)
NZB_MISS_DAYS = 7.0  # a row the indexers have no exact NZB for (qualify: no_exact_nzb) is searched again after this long, not every night
HASH_RETRY_MAX = 3  # a substitute's stopped hash build is tried again this many times per process (each reads the whole file)
HASH_GAVE_UP_RETRY = 12 * 3600.0  # after HASH_RETRY_MAX stops a hash build is asked again this seldom (the whole-file read budget still bounds it); so is an UNDECIDED promote
GONE_NOTE = "L gone: removed by the arr or the user"  # its stub goes after the orphan grace, once the arr is asked again
ORPHAN_NOTES = ("L replaced", RESTORED_NOTE, GONE_NOTE)  # failed rows whose stub the orphan cleanup may remove
# ops.REASON_OTHER_ID_LINK: a promote waits because L holds another tracked row's link
SHUFFLE_REASON = "L is another offloaded id's link; promote waits"
GRAB_QUEUE_CACHE = 60.0  # one read of the arr queues serves the demote candidates for this long
GRAB_QUEUE_FAIL_CACHE = 600.0  # a read that failed (a hung arr) is not repeated for this long
ARR_IMPORT_EVERY = 600.0  # the arrs' queues are read for finished downloads awaiting import this often
ARR_RELINK_AFTER = 1800.0  # L detached for an import that did not happen is put back after this long
ARR_RELINK_GIVE_UP = 6 * 3600.0  # ... or this long, whatever the arr says
GONE_DAYS = 7.0  # L missing this long, with the arr saying it has no file for the item (TIERING_L_GONE_DAYS; 0: never)
GONE_LOOKUP_EVERY = 3600.0  # a row whose L is missing is looked up in the arrs this often
GONE_LOOKUPS_PER_PASS = 10  # arr lookups for missing L per pass: a few calls each, never a sweep
WANT_LOCATE_SPACING = 120.0  # a want on a row whose L is missing asks the arrs about that row this often at most
WANT_LOCATE_PER_HOUR = 20  # ... and in all this many times an hour, so a bad path cannot hammer the arrs
MOUNT_NEEDS_S = 600.0  # a mount dead for this long needs a person
GONE_MASS = 25  # this many rows past the grace at once look like an unmounted disk, not deletions: act on none
# ops events, alerted once per id
ALERT_EVENTS = ("promote_short_remote", "takeover_orphan", "substitute_hash_failed",
                "substitute_arr_unsettled", "substitute_plex_unsettled",
                "promote_disk_full", "promote_write_error", "promote_stub_unrepairable", "nzb_corrupt",
                "parity_repaired", "parity_repair_failed")
ONCE_KINDS = ALERT_EVENTS + ("l_missing", "l_gone", "promote_stuck", "lost_file",
                             "substitute_hash_gave_up", "orphan_l_incomplete", "lost_l_missing",
                             "l_shuffle", "nzb_repeat_stopped", "nzb_list_problem")  # alerted once per id, ever
REPLACE_COOLDOWN_S = 6 * 3600.0  # a row a background replace was tried for waits this long for the next try
BACKOFF_MAX = 6 * 3600.0  # promote retry delay: RETRY_DELAY doubling, capped here
FAIL_ALERT_AFTER = 3  # failures in a row per id before an alert
# the failure at which the retry delay first reaches BACKOFF_MAX: the code has failed for a long spell (about 11 h)
NEEDS_AFTER = next(n for n in range(1, 40) if RETRY_DELAY * 2 ** (n - 1) >= BACKOFF_MAX)
REGISTER_KEYS = ("listed", "missing_local", "ambiguous", "errors")  # required in the result
HISTORY_DROP = 0.20  # a Plex history this much shorter than last time is not trusted
HISTORY_EDGE = 120.0  # plays this close to the window edge are not counted as expected
CHECK_EVERY_H = 24.0  # the integrity check runs nightly: when the last start is this old (TIERING_CHECK_EVERY_H)
CHECK_MAX_H = 4.0  # ... and stops starting rows after this long, to go on the next night (TIERING_CHECK_MAX_H)
CUE_GAP_BATCH = 200  # manifests given a cue_gap per pass
ENDS_NIGHT = 10 * 10 ** 9  # most to download in a night for cue-aligned ends (substitute.add_seams)
CUE_GAP_SECS = 2.0  # and none is begun after this long: each reads a file's index, and the pass waits for it
REDOWNLOAD_MAX = 3  # lost rows acted on per night (TIERING_REDOWNLOAD_MAX_PER_NIGHT)
WEEKLY_RETRY = 3600.0  # after a failed weekly check, wait this long before trying again
PAGE_CHECK_FRESH = 1800.0  # a play-screen open re-checks an offloaded row last checked longer ago than this
PAGE_OPEN_TTL = 120.0  # a play-screen open the checker has not reached in this long is dropped
PAGE_HEAD_MIN_S = 120.0  # a swap a play-screen open starts keeps this much play time as its head: it must beat the play button
PAGE_SWAP_RETRY = 120.0  # a page-open swap that waited for a viewer is tried again after this long (the swap's own 1 h deferral is lifted)
PAGE_SWAP_RETRY_MAX = 480.0  # ... each further wait twice as long, up to this (below WATCHED_TTL: _open_idle takes looks further apart for a new open)
SWAP_LOOK_AGAIN_S = 60.0  # a loss decided longer ago than this is looked at once more right before its swap
PAGE_SWAP_WAIT = 6 * 3600.0  # ... and goes to the re-download flow after this long
WARM_WAIT_S = 120.0  # a rebuild waits this long for the alternative that is being prepared
TWIN_IMPORT_S = 300.0  # an import of a twin is waited for this long at most
TWIN_FIX_NIGHT = 20  # twins imported again a night, from the archived NZB: 10 to 30 s each
STAND_NEW_NIGHT = 100  # new standing imports a night: each an import and the STAT of its NZB (about 40 s), an hour in all
PAGE_FIX_MAX = 2  # restores of lost files started by a play-screen open at once; a play is never held by it
PAGE_WAIT_KEY = "page_wait:"  # kv prefix: one parked page-open swap per row
FOLLOW_POLL = 0.25  # the tierfs event file is read this often (a want starts a promote within 1 s)
WANT_SPACING = 60.0  # wanted attempts on one id are at least this far apart
MARK_CHECK_SPACING = 3.0  # a want inside WANT_SPACING has the row's marker checked at most this often
READER_CHECK_TTL = 20.0  # the open-reader scan of a promoting file is reused this long
WATCHED_TTL = 600.0  # a file counts as watched this long after its last want or live-session sighting
STUB_OPEN_CAP_S = 3600.0  # a file seen open this long, with no want and no session sighting in that time, holds no swap any more (_open_idle)
YIELD_POLL = 0.5  # a paused promote or demote looks this often for the watched promotes to end
HEAD_FRAC = 0.20  # the head kept on disk is at most this share of the file (the cap) ...
HEAD_MIN_S = 1200.0  # ... and holds this much play time (TIERING_HEAD_MIN_S), whichever is smaller
SHORT_START_S = 300.0  # --shorten without TIERING_SHORT_START_S: a live rebuild's first picture took up to 140 s
SHORT_PER_NIGHT = 10
MIN_PLAY_S = 1800.0  # a file with less play time than this stays whole (TIERING_MIN_PLAY_S)
ATIME_EVERY = 600.0  # whole files are checked for a read this often (a stat of each)
ATIME_SLACK = 1.0  # an access time this much newer than the one we noted is a read
# Plex reads a new or replaced file for its own analysis (previews, intro and credits
# markers, loudness) soon after it lands. A read this soon after the file's modification
# time or its first registration is that analysis, not a person.
IMPORT_GRACE = 3 * DAY
WANT_FRESH = 900.0  # a want older than this is not a player waiting any more (TIERFS_WAIT_S)
# Used only when the state module does not export COLUMNS.
FALLBACK_COLUMNS = ("sha256", "nzb_path", "nzb_path2", "remote_path", "restore_score",
                    "restore_note", "last_check_ts", "last_stat_ok_ts")


# --------------------------------------------------------------------------
# config


def parse_gate_map(spec: str) -> list[tuple[str, str]]:
    """TIERING_GATE_PATH_MAP: `disk_prefix=deluge_prefix` entries, comma separated.
    Several disk prefixes may map to one Deluge prefix."""
    return paths.parse_path_map(spec)


def gate_path(path: str, pairs):
    """A disk path in Deluge's namespace, or None when no entry covers it. An unmapped
    path must never reach the gate: it would match no torrent and read as free."""
    for disk, deluge in pairs:
        if path == disk or path.startswith(disk + "/"):
            return deluge + path[len(disk):]
    return None


def _covered(disk: str, pairs) -> bool:
    return any(disk == d or disk.startswith(d + "/") for d, _ in pairs)


def parse_window(spec: str) -> tuple[int, int]:
    """"HH:MM-HH:MM" -> (start, end) in minutes after local midnight."""
    try:
        a, b = spec.split("-")
        out = []
        for t in (a, b):
            h, m = t.strip().split(":")
            h, m = int(h), int(m)
            if not ((0 <= h < 24 and 0 <= m < 60) or (h == 24 and m == 0)):
                raise ValueError
            out.append(h * 60 + m)
    except ValueError:
        raise ValueError(f"bad TIERING_DEMOTE_WINDOW {spec!r}; expected HH:MM-HH:MM") from None
    if out[0] == out[1]:
        raise ValueError("TIERING_DEMOTE_WINDOW start and end are equal")
    return out[0], out[1]


MOVERS_AT = 3  # o'clock, local: the server's movers start, and no long check runs into them


def until_movers(now: float) -> float:
    """Seconds until they start next."""
    dt = datetime.fromtimestamp(now)
    at = dt.replace(hour=MOVERS_AT, minute=0, second=0, microsecond=0)
    return ((at if at > dt else at + timedelta(days=1)) - dt).total_seconds()


def night_start(now: float, window: tuple[int, int]) -> float | None:
    """Start (epoch) of the local night `now` is in, or None outside the window.
    Handles windows that cross midnight."""
    s, e = window
    dt = datetime.fromtimestamp(now)
    mins = dt.hour * 60 + dt.minute
    day = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if s < e:
        if not (s <= mins < e):
            return None
        return (day + timedelta(minutes=s)).timestamp()
    if mins >= s:
        return (day + timedelta(minutes=s)).timestamp()
    if mins < e:
        return (day - timedelta(days=1) + timedelta(minutes=s)).timestamp()
    return None


def night_of(now: float, window: tuple[int, int]) -> float:
    """The night `now` counts for: the one it is in, in the daily break the one that began at the last window start
    (what is offloaded in the break belongs to it: nothing resets at the break's start, the next start rolls it)."""
    cur = night_start(now, window)
    if cur is not None:
        return cur
    day = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    t = (day + timedelta(minutes=window[0])).timestamp()
    return t if t <= now else (day - timedelta(days=1) + timedelta(minutes=window[0])).timestamp()


def next_night_start(now: float, window: tuple[int, int]) -> float:
    """Start of the night `now` is in, or of the next one."""
    cur = night_start(now, window)
    if cur is not None:
        return cur
    day = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    t = (day + timedelta(minutes=window[0])).timestamp()
    if t <= now:
        t = (day + timedelta(days=1, minutes=window[0])).timestamp()
    return t


def _norm_only(p: str) -> str:
    """One allowlist or row path, compared exactly: stripped, no trailing slash."""
    p = p.strip()
    return p.rstrip("/") if len(p) > 1 else p


def parse_only_paths(spec) -> frozenset:
    """TIERING_ONLY_PATHS: library paths (as stored, share paths) that may be offloaded.
    Comma or newline separated; `@file` names a file with one path per line. `#` lines
    and blanks are ignored. `all` means no allowlist. A blank value also parses to the empty
    set, but Config.only_unset marks it and the runner then refuses to demote. Errors never
    name a path."""
    spec = (spec or "").strip()
    if not spec or spec.lower() == "all":
        return frozenset()
    if spec.startswith("@"):
        try:
            with open(spec[1:].strip(), encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError as e:
            raise ValueError(f"TIERING_ONLY_PATHS file cannot be read ({type(e).__name__})")
        out = {_norm_only(x) for x in lines if x.strip() and not x.strip().startswith("#")}
        if not out:  # an empty list must not silently widen the allowlist to everything
            raise ValueError("TIERING_ONLY_PATHS file holds no paths")
        return frozenset(out)
    parts = [x for line in spec.splitlines() for x in line.split(",")]
    out = frozenset(_norm_only(x) for x in parts if x.strip() and not x.strip().startswith("#"))
    if not out:  # set but only commas or comments: never widen to "every file"
        raise ValueError("TIERING_ONLY_PATHS is set but holds no paths")
    return out


def _flag(v) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    db: str
    tierfs_mount: str = ""
    manifests: str = ""
    bg_budget_file: str = ""  # tierfs writes the background byte budget here (day, spent_bytes, limit_bytes)
    events: str = ""
    stub_roots: str = ""
    apply: bool = False
    promote_concurrency: int = 2
    ahead_keep_free_gb: float = 200.0  # a promote nobody waits for leaves this much of the disk free (at most 5% of it)
    demote_concurrency: int = 1  # demotes at once
    demote_per_disk: int = 1  # of those, at most this many on one array disk
    window: tuple = (120, 360)
    demote_bytes_per_night: int = 200 * GB
    path_map: list = field(default_factory=list)
    gate_path_map: list = field(default_factory=list)
    alerts: str = ""
    alert_channel: object = None  # alerting.Channel (webhook delivery); None: the file and the log only
    http: str = "127.0.0.1:8471"
    pass_seconds: float = PASS_INTERVAL
    hot: hotset.Cfg = field(default_factory=hotset.Cfg)
    head_min_s: float = HEAD_MIN_S
    short_start_s: float = 0.0  # TIERING_SHORT_START_S: the head of a movie nobody watches (shortstart.py); 0 = off
    # TIERING_FULLY_REMOTE=1: a file with three whole copies keeps only its header, its index and a few MB (shortstart.copies,
    # ops.small_head); takes the place of TIERING_SHORT_START_S
    fully_remote: bool = False
    short_per_night: int = SHORT_PER_NIGHT  # TIERING_SHORT_PER_NIGHT: offloaded movies cut down to it a night
    min_play_s: float = MIN_PLAY_S
    only_paths: frozenset = frozenset()  # empty: no allowlist; else only these may be demoted
    only_unset: bool = False  # TIERING_ONLY_PATHS blank or missing: demotes refused (`all` lifts the limit)
    only_spec: str = ""  # "@file" form of TIERING_ONLY_PATHS: re-read at the start of each pass
    max_bg_reads: int = bgreads.DEFAULT_MAX  # TIERING_MAX_BG_READS: whole-file remote reads per rolling 20 h
    qualify_full_read: bool = False  # TIERING_QUALIFY_FULL_READ: a qualify may read the whole upload back
    orphan_grace_days: float = 7.0  # 0 turns the orphan stub cleanup off
    nzb_dir: str = ""  # TIERING_NZB_DIR: the NZB archive; "nzb" beside the database when empty
    auto_restore: bool = False  # TIERING_AUTO_RESTORE: restore from the restore path when the exact copy is bad
    # TIERING_REBUILD_GATE=0: offload files a live rebuild could not fill too (the e2e stack's fake media)
    rebuild_gate: bool = True
    # TIERING_CLASS_OFFLOAD=1: besides the path list, a file whose class and sound the promote jobs allowed (classgate)
    class_offload: bool = False
    plex_db_dir: str = ""  # Plex's Databases folder: a file its checks have not finished stays whole (plexdone.py)
    check_every_h: float = CHECK_EVERY_H
    check_max_h: float = CHECK_MAX_H
    auto_redownload: bool = True  # TIERING_AUTO_REDOWNLOAD (only acts with apply)
    redownload_max: int = REDOWNLOAD_MAX
    confirm_delay_s: float = 3600.0  # TIERING_LOST_CONFIRM_DELAY_S: a lost verdict must hold twice, this far apart
    l_gone_days: float = GONE_DAYS
    auto_switch: bool = True  # TIERING_AUTO_SWITCH: move watchers to the restore path on an unrepairable chunk
    arr_guard_s: float = 15.0  # TIERING_ARR_GUARD_S: arr_guard's own timer, apart from the passes
    cue_gap_backfill: bool = True  # TIERING_CUE_GAP_BACKFILL: add cue_gap to older manifests, 200 per pass
    auto_replace: bool = True  # TIERING_AUTO_REPLACE: replace a dead remote, or a local file with no exact NZB, by a qualifying release (only acts with apply)

    @classmethod
    def from_env(cls, env=None) -> "Config":
        e = os.environ if env is None else env
        windows.install(e)  # here, so that jobs beside the runner are covered too; empty setting: off
        db = e.get("TIERING_DB", "")
        if not db:
            raise ValueError("TIERING_DB must be set")
        d = hotset.Cfg()
        hot = hotset.Cfg(
            new_days=float(e.get("TIERING_NEW_DAYS") or d.new_days),
            idle_days=float(e.get("TIERING_IDLE_DAYS") or d.idle_days),
            near_end_eps=int(e.get("TIERING_NEAR_END_EPS") or d.near_end_eps),
            max_stream_kbps=int(e.get("TIERING_MAX_STREAM_KBPS") or 0),
            keep_4k=_flag(e.get("TIERING_KEEP_4K")),
            never_sections=tuple(s.strip() for s in
                                 (e.get("TIERING_NEVER_SECTIONS", "Adult")).split(",") if s.strip()),
        )
        gate_map = parse_gate_map(e.get("TIERING_GATE_PATH_MAP", ""))
        spec = (e.get("TIERING_ONLY_PATHS") or "").strip()
        only_spec = spec if spec.startswith("@") else ""
        try:
            only = parse_only_paths(spec)
        except ValueError:
            # no paths is never "every file", and never a refused start either: a runner that
            # does not start promotes nothing, and a viewer of an offloaded file gets a read
            # error. Demotes are refused until an @file holds paths (an inline value: as unset)
            only = None
        apply = e.get("TIERING_APPLY") == "1"
        if apply and not gate_map:
            raise ValueError(
                "TIERING_APPLY=1 needs TIERING_GATE_PATH_MAP (runner paths to the torrent "
                "client's /data paths). Without it the glacier gate reads every file as free")
        # shortcut: a /disk* rule expands once here; a disk that gets the library folder later is seen after
        # the next restart. A stub folder is made on each expanded disk that carries the library
        stub_roots = ",".join(paths.stub_roots(e.get("TIERFS_STUB_ROOTS", "")))
        if apply and not stub_roots:
            raise ValueError(
                "TIERING_APPLY=1 needs TIERFS_STUB_ROOTS (one stub directory per disk; ops "
                "picks the one on the same disk as the file)")
        path_map = paths.parse_path_map(e.get("TIERING_PATH_MAP", ""))
        if apply and "*" in e.get("TIERFS_STUB_ROOTS", ""):
            for r in stub_roots.split(","):  # 0755, the runner's own user (root in the container)
                if any(paths._under(disk, os.path.dirname(r)) for _s, disk in path_map):
                    try:
                        os.makedirs(r, mode=0o755, exist_ok=True)
                    except OSError as x:  # full or read-only: `_pick_stub_root` refuses its files, the other disks go on
                        log.warning("config: no stub folder %s (%s)", r, type(x).__name__)
            log.info("config: the disk rule found the library on %s", ", ".join(d for _s, d in path_map))
        if apply:
            for var in ("TIERFS_EVENTS", "TIERFS_MOUNT", "TIERFS_MANIFESTS"):
                if not e.get(var):
                    raise ValueError(f"TIERING_APPLY=1 needs {var}")
            evdir = os.path.dirname(os.path.abspath(e["TIERFS_EVENTS"]))
            if not os.path.isdir(evdir):
                raise ValueError(f"TIERFS_EVENTS directory {evdir} does not exist")
            for _share, disk in path_map:
                if not _covered(disk, gate_map):
                    raise ValueError(
                        f"TIERING_GATE_PATH_MAP does not cover the disk prefix {disk} of "
                        "TIERING_PATH_MAP; the gate would never see its files")
        return cls(
            db=db,
            tierfs_mount=os.path.normpath(e["TIERFS_MOUNT"]) if e.get("TIERFS_MOUNT") else "",
            manifests=e.get("TIERFS_MANIFESTS", ""),
            bg_budget_file=e.get("TIERFS_BG_BUDGET_FILE") or (
                os.path.join(e["TIERFS_MANIFESTS"], "bg_budget.json") if e.get("TIERFS_MANIFESTS") else ""),
            events=e.get("TIERFS_EVENTS", ""),
            stub_roots=stub_roots,
            apply=apply,
            promote_concurrency=max(1, int(e.get("TIERING_PROMOTE_CONCURRENCY") or 2)),
            ahead_keep_free_gb=float(e.get("TIERING_AHEAD_KEEP_FREE_GB") or 200),
            demote_concurrency=max(1, int(e.get("TIERING_DEMOTE_CONCURRENCY") or 1)),
            demote_per_disk=max(1, int(e.get("TIERING_DEMOTE_PER_DISK") or 1)),
            window=parse_window(e.get("TIERING_DEMOTE_WINDOW") or "02:00-06:00"),
            demote_bytes_per_night=int(float(e.get("TIERING_DEMOTE_GB_PER_NIGHT") or 200) * GB),
            path_map=path_map,
            gate_path_map=gate_map,
            alert_channel=alerting.channel_from_env(e),
            alerts=e.get("TIERING_ALERTS") or os.path.join(
                os.path.dirname(os.path.abspath(db)), "alerts.jsonl"),
            http=e.get("TIERING_HTTP") or "127.0.0.1:8471",
            pass_seconds=float(e.get("TIERING_PASS_SECONDS") or PASS_INTERVAL),
            hot=hot,
            head_min_s=max(0.0, float(e.get("TIERING_HEAD_MIN_S") or HEAD_MIN_S)),
            short_start_s=0.0 if (remote := (e.get("TIERING_FULLY_REMOTE") or "").strip() == "1")
            else max(0.0, float(e.get("TIERING_SHORT_START_S") or 0)),
            fully_remote=remote,
            short_per_night=max(0, int(e.get("TIERING_SHORT_PER_NIGHT") or SHORT_PER_NIGHT)),
            min_play_s=max(0.0, float(e.get("TIERING_MIN_PLAY_S") or MIN_PLAY_S)),
            only_paths=only or frozenset(),
            only_unset=not spec or (only is None and not only_spec),
            only_spec=only_spec,
            max_bg_reads=bgreads.max_from_env(e),
            qualify_full_read=_flag(e.get("TIERING_QUALIFY_FULL_READ")),
            nzb_dir=e.get("TIERING_NZB_DIR") or os.path.join(
                os.path.dirname(os.path.abspath(db)), "nzb"),
            orphan_grace_days=max(0.0, float(
                7.0 if e.get("TIERING_ORPHAN_GRACE_DAYS") in (None, "")
                else e["TIERING_ORPHAN_GRACE_DAYS"])),
            auto_restore=_flag(e.get("TIERING_AUTO_RESTORE")),
            rebuild_gate=e.get("TIERING_REBUILD_GATE", "1").strip() != "0",
            class_offload=_flag(e.get("TIERING_CLASS_OFFLOAD")),
            plex_db_dir=(e.get("TIERING_PLEX_DB_DIR") or "").strip(),
            cue_gap_backfill=e.get("TIERING_CUE_GAP_BACKFILL", "1").strip() != "0",
            check_every_h=max(0.1, float(e.get("TIERING_CHECK_EVERY_H") or CHECK_EVERY_H)),
            check_max_h=max(0.01, float(e.get("TIERING_CHECK_MAX_H") or CHECK_MAX_H)),
            auto_redownload=e.get("TIERING_AUTO_REDOWNLOAD", "1").strip().lower()
            not in ("0", "false", "no", "off"),
            auto_switch=e.get("TIERING_AUTO_SWITCH", "1").strip().lower()
            not in ("0", "false", "no", "off"),
            auto_replace=e.get("TIERING_AUTO_REPLACE", "1").strip().lower()
            not in ("0", "false", "no", "off"),
            redownload_max=max(1, int(e.get("TIERING_REDOWNLOAD_MAX_PER_NIGHT") or REDOWNLOAD_MAX)),
            confirm_delay_s=max(0.0, float(e.get("TIERING_LOST_CONFIRM_DELAY_S") or 3600.0)),
            l_gone_days=max(0.0, float(e.get("TIERING_L_GONE_DAYS") or GONE_DAYS)),
            arr_guard_s=max(1.0, float(e.get("TIERING_ARR_GUARD_S") or 15.0)),
        )


# --------------------------------------------------------------------------
# logging: never let the Plex token reach a log line


class Redact(logging.Filter):
    def filter(self, record):
        tok = os.environ.get("PLEX_TOKEN", "")
        if not tok:
            return True
        msg = record.getMessage()
        if record.exc_info:
            record.exc_text = "".join(traceback.format_exception(*record.exc_info))
            record.exc_info = None
        if tok in msg:
            record.msg, record.args = msg.replace(tok, "***"), ()
        if record.exc_text and tok in record.exc_text:
            record.exc_text = record.exc_text.replace(tok, "***")
        return True


log.addFilter(Redact())


# --------------------------------------------------------------------------
# dependencies (state, ops, qualify, glacier gate)


def _struck_words(q) -> str:
    """" (struck: w1, w2)" for the listings a qualify struck or passed over, else ""."""
    words: list = []
    for v in (getattr(q, "steps", None) or {}).values():
        for w in (v.get("struck_why") or ()) if isinstance(v, dict) else ():
            if str(w) not in words:
                words.append(str(w))
    return f" (struck: {', '.join(words)})" if words else ""


@dataclass
class Deps:
    """state: module-like with open_db/get/set_state/upsert/list_files/log_event.
    promote(db, row, apply) and demote(db, row, apply) return an ops `Result`.
    qualify(row) returns an object with .ok, .reasons and .fields.
    gate(lib_path) returns "free", "pause" or "wait"; only "free" may be demoted."""
    state: object
    promote: Callable
    demote: Callable
    qualify: Callable
    gate: Callable
    register: Callable | None = None  # register(db, apply) -> dict, once a night
    weekly: Callable | None = None  # weekly(db) runs weekly.run_weekly; flags come as events
    # page_opens(stop) yields the rating key of each play-screen open (plex_watch.page_opens);
    # None: no check on a play-screen open
    page_opens: Callable | None = None
    # the first minutes of a file whose page was opened (pagestart.Store; its fetch bound to our reader). None: no page start.
    page_start: object | None = None
    # arrs() -> redownload.Arrs (built on first use) and altmount_ok() -> bool; None: no
    # automatic re-download
    arrs: Callable | None = None
    altmount_ok: Callable | None = None
    # open_holders(path) -> list of pids holding the file open (tierfs included); a -1 entry
    # means "not clear". None: the orphan cleanup cannot tell, so it keeps every stub.
    open_holders: Callable | None = None
    # relink(db, row, mount_wait) -> "ok" | "relinked" | "skip: why": points an offloaded L at
    # TIERFS_MOUNT when its symlink names the entry in another directory (ops.relink_to_mount).
    relink: Callable | None = None
    # restore(db, row, apply, keep_name) -> ops Result: brings the file back as the restore path's
    # release (ops.restore_from_path). None: no restore (the auto trigger only logs).
    restore: Callable | None = None
    # switch_plex() -> switch_live.Plex and switch_mapper (switch_live.default_map's shape): the
    # automatic live switch builds them on use when None.
    # substitute(db, row, apply, keep_name) -> ops Result: the live switch target with no local copy
    # (substitute.make_restore). None: the live switch falls back to `restore`.
    substitute: Callable | None = None
    # prove_backup(db, row, path) -> dict: the GPU-free proof of one backup (substitute.prove_backup).
    prove_backup: Callable | None = None
    # hash_resume(db, id) -> bool: finish a substitute's hash build that a restart cut short.
    hash_resume: Callable | None = None
    # swap_recover(db): finish or undo a substitute swap a crash cut short (its journal);
    # settle_plex(db): carry the watch state over; original_held(db, id): keep a swapped-out
    # original's stub until its substitute is proven (substitute.py)
    swap_recover: Callable | None = None
    settle_plex: Callable | None = None
    settle_arr: Callable | None = None
    original_held: Callable | None = None
    # swap_original(db, id) -> bool: the row is (or may be) a swap's original, whose undo can still bring it back
    swap_original: Callable | None = None
    switch_plex: Callable | None = None
    switch_mapper: Callable | None = None
    # recheck(db, row, offset) -> bool: the chunk at `offset` of the exact copy reads right now
    # (after the pauses qualify uses for a passing AltMount fault). None: a bad chunk fails the
    # row at once.
    recheck: Callable | None = None
    # fill_marker(db, id, terminal, offset, recheck) -> str: writes (terminal True) or takes out
    # (False) the `failed` line tierfs ends a waiting player read on (ops.sync_fill_failed).
    # None: no marker; a player waits TIERFS_WAIT_S on a row nothing will fetch.
    fill_marker: Callable | None = None
    # grab(db, id) -> context manager held while a switch, substitute or restore works on the
    # row (ops.grab_lock): no marker is written meanwhile, in this process or another.
    grab: Callable | None = None
    # id_lock(db, id) -> context manager yielding True when the row's per-id flock (ops._id_lock, the
    # one promote and restore hold) is taken: the re-download deletes nothing while it is held elsewhere.
    id_lock: Callable | None = None
    # confirm_exact(db, row) -> "readable" | "gone" | "unsure": the independent check a lost row must
    # pass before anything is deleted (lostcheck.confirm). None: nothing is ever deleted.
    confirm_exact: Callable | None = None
    # stat_ids(ids) -> {provider: {"status": "ok" | "missing" | "unchecked", "missing_ids"}}: one STAT of a
    # few message-ids on every provider (qualify.stat_ids): the second look before a lost row's swap.
    stat_ids: Callable | None = None
    # doubt(keys) -> int: one doubtful mark per upload content key AltMount failed to import on
    # a night that was not an AltMount incident (qualify.doubt_uploads; a second night's mark
    # strikes the upload). None: AltMount failures never strike anything.
    doubt: Callable | None = None
    # room() -> bool: every search site has more than 15 % of its search and grab budget left (NewznabClient.has_room)
    room: Callable | None = None
    # strike(keys) -> int: strike each upload content key at once (qualify.strike_uploads): an upload
    # whose lost articles were rebuilt from its PAR2 is damaged and must not be offloaded again.
    strike: Callable | None = None
    # rebuild_blockers(path) -> None, or why a live rebuild could not fill a lost stretch of this
    # file (stitch.rebuild_blockers): such a file stays local. None: no check.
    rebuild_blockers: Callable | None = None
    # stat_each(path) -> {provider: {"status", "missing_ids", ...}} (qualify.stat_detail). None: no short start.
    stat_each: Callable | None = None
    # stat_both(path) -> bool: every film-data article is on every provider, not only on some. None: nothing goes fully remote.
    stat_both: Callable | None = None
    # stat_pool(ids) -> how many of these articles no provider has. None: a film's own upload is held to stat_both too.
    stat_pool: Callable | None = None
    # seams(db, id) -> ops Result: the cue-aligned ends of a swapped-in or imported row that lacks them (substitute.add_seams)
    seams: Callable | None = None
    # repair_exact(db, row, lib, tmp, want) -> (repair.Hook, stats) or None: writes the row's file with its lost
    # pieces rebuilt from the upload's PAR2 to tmp (sha256 `want`); None: no repair is allowed. Raises RepairFailed.
    repair_exact: Callable | None = None


def _http_gate(cfg: Config):
    """Glacier gate over the tiering API (TIERING_API). Anything but an
    explicit "free" is "wait". It gets the disk path, mapped into Deluge's
    namespace by TIERING_GATE_PATH_MAP="disk_prefix=deluge_prefix,..."."""
    import urllib.request
    api = os.environ.get("TIERING_API", "").rstrip("/")
    pairs = cfg.gate_path_map

    def gate(path):
        if not api:
            return "wait"
        mapped = gate_path(path, pairs)
        if mapped is None:
            log.warning("gate: %s is under no TIERING_GATE_PATH_MAP entry; not free", path)
            return "wait"
        try:
            req = urllib.request.Request(
                api + "/tiering/torrent-gate?format=tsv",
                data=mapped.encode(), method="POST",
                headers={"Content-Type": "text/plain"})
            with urllib.request.urlopen(req, timeout=30) as r:
                first = r.read().decode("utf-8", "replace").splitlines()
            return first[0].split("\t")[0].strip() if first else "wait"
        except (OSError, ValueError):
            return "wait"
    return gate


def _takes(fn, name) -> bool:
    """True when `fn` accepts the keyword argument `name`."""
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _accepts(fn, name) -> bool:
    """Like _takes, and also true when `fn` has a ``**kwargs``."""
    try:
        ps = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in ps or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in ps.values())


def _unlinked(row) -> bool:
    """A substitute still being built: `offloaded` with no L yet. Its original owns L (and is the
    arr's file) until the swap links the new row, so no check of L, the arr or Plex applies to it:
    the arr's file there is the original's, never an upgrade that replaced this row."""
    return row.get("state") == "offloaded" and not row.get("lib_path")


def _cue_next_fits(man) -> bool:
    """A manifest's cue_next has one byte per chunk of its middle (or there are no video cues): tierfs uses no other."""
    if "cue_next" not in man:
        return False
    mid = man["size"] - man["tail_len"] - int(man.get("head_len") or 0)
    return man.get("cue_gap") == 0 or len(base64.b64decode(man["cue_next"])) == -(-mid // man["chunk_size"])


def _stat_key(path):
    """(inode, size, mtime) of a file, None when it is not there: enough to see a change."""
    try:
        s = os.stat(path)
    except OSError:
        return None
    return (s.st_ino, s.st_size, s.st_mtime_ns)


def _arrs_from_env(cfg: Config):
    """``arrs()``: the Radarr/Sonarr clients for re-downloads, built on first use (a dry run
    or a missing arr setting never stops the start). None when no arr URL is set."""
    cache: list = []

    def arrs():
        if not cache:
            from . import redownload, register
            radarrs, sonarrs = register.clients_from_env()
            if not radarrs and not sonarrs:
                cache.append(None)
            else:
                cache.append(redownload.Arrs(
                    radarrs, sonarrs, paths.parse_path_map(os.environ.get("TIERING_ARR_PATH_MAP")),
                    paths.parse_path_map(os.environ.get("TIERING_PATH_MAP"))))
        return cache[0]
    return arrs


# Test only: a stretch "gone from Usenet" on one real file, so a live stitch can be watched.
TEST_DEAD_FILE = "/state/test-dead.json"


VIEWER_TTL_S = 10.0


def _viewer_pos(row, plex=None, clock=time.monotonic):
    """For the fill's torrent wait: the play position (s) of the furthest-behind Plex session on this file,
    read at most every VIEWER_TTL_S; None when none is listed or Plex does not answer."""
    seen = [None, None]  # (when read, position)

    def pos():
        now = clock()
        if seen[0] is None or now - seen[0] >= VIEWER_TTL_S:
            seen[0] = now
            try:
                from . import switch_live  # lazy, as elsewhere here
                ss = switch_live.find_sessions(plex or switch_live.Plex(), row.get("lib_path"))
                seen[1] = min((s["view_offset_ms"] / 1000.0 for s in ss), default=None)
            except Exception:  # noqa: BLE001  # the read position decides, as before
                seen[1] = None
        return seen[1]
    return pos


def _test_dead(id, path=None) -> list:
    """The byte ranges TEST_DEAD_FILE (or TIERING_TEST_DEAD_FILE) lists for row `id`:
    {"<row id>": [[lo, hi], ...]}; "<row id>:own" lists those gone from its own upload alone. No file, a bad file or no entry: [] (the normal case)."""
    path = path or os.environ.get("TIERING_TEST_DEAD_FILE") or TEST_DEAD_FILE
    try:
        with open(path) as f:
            spans = json.load(f).get(id) or []
        return [(int(lo), int(hi)) for lo, hi in spans if int(hi) > int(lo) >= 0]
    except (OSError, ValueError, TypeError, AttributeError):
        return []


# Test only: an offloaded row the planner never promotes. A smoke re-offloads a row it played today,
# whose recent reads would bring it straight back; a live viewer's want still promotes it. {"<row id>": true}
TEST_HOLD_FILE = "/state/test-hold.json"


def _test_hold(id, path=None) -> bool:
    path = path or os.environ.get("TIERING_TEST_HOLD_FILE") or TEST_HOLD_FILE
    try:
        with open(path) as f:
            return json.load(f).get(id) is True
    except (OSError, ValueError, AttributeError):
        return False


# Test only: a row whose remote cannot be read at all, so the "remote unreadable" route (switch the
# viewer, else replace, else the lost flow) can be run live on one real file. {"<row id>": true}
TEST_UNREADABLE_FILE = "/state/test-unreadable.json"


class TestUnreadable(OSError):
    """The read error of a test-unreadable row: ops._read_error fails the row after
    READ_ERROR_LIMIT promotes without waiting out TIERING_READ_ERROR_SPAN_S."""
    span_s = 0.0
    __test__ = False  # pytest: not a test class


# Test only: the rows a test setup keeps a hold copy of, {"<row id>": {...}}, until the row is whole again. A test's
# own marks go when it ends; this entry stays, so a test row's later promote (the planner's, after the test played
# it) is still known as a test row's.
TEST_HOLDCOPY_FILE = "/state/sync-test/hdr-hold.json"


def _test_holdcopy(id, path=None) -> bool:
    path = path or os.environ.get("TIERING_TEST_HOLDCOPY_FILE") or TEST_HOLDCOPY_FILE
    try:
        with open(path) as f:
            return bool(json.load(f).get(id))
    except (OSError, ValueError, AttributeError):
        return False


def _req_result(d, name):
    """The rows of a request's result file, {} when there is none."""
    try:
        with open(os.path.join(d, name + ".result.json")) as fh:
            return dict(json.load(fh)["rows"])
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _req_dir() -> str:
    return os.environ.get("TIERING_OFFLOAD_REQ_DIR") or REQ_DIR


def _hold_copy_size(id) -> int:
    """Size of the hold copy a test setup made of the row (the original, kept until the row is whole again), -1 if none."""
    path = os.environ.get("TIERING_TEST_HOLDCOPY_FILE") or TEST_HOLDCOPY_FILE
    try:
        with open(path) as f:
            return os.path.getsize((json.load(f).get(id) or {}).get("hold_path") or "")
    except (OSError, ValueError, AttributeError):
        return -1


def _test_row(id) -> bool:
    """A row a test owns (held, test-dead, test-unreadable, or kept a hold copy of). Its failures are
    the test's to report: a test-dead stretch fails on purpose, and no test row may stop the night's
    demotes, also after its test ended."""
    return bool(_test_hold(id) or _test_unreadable(id) or _test_dead(id) or _test_holdcopy(id))


# Test only: a row with test-dead stretches that is repaired from PAR2 all the same (the stretches' loss is
# fake: its upload is not struck, no repair state is kept). Without an entry such a row keeps the old
# failure path. {"<row id>": true}. "torrent" instead of true: such a row reads its torrent copy all the same;
# without it a finished torrent brings the stretch and the test's rebuild never runs (4239b, 12-26).
TEST_PAR2_FILE = "/state/test-par2.json"


# Test only: rows that are on the list and still go only with two twins. {"<row id>": true}
TEST_TWINS_FILE = "/state/test-twins.json"


def _test_par2(id, path=None, want=True) -> bool:
    path = path or os.environ.get("TIERING_TEST_PAR2_FILE") or TEST_PAR2_FILE
    try:
        with open(path) as f:
            return json.load(f).get(id) == want
    except (OSError, ValueError, AttributeError):
        return False


def _repair_hook(db, row, arts, dead, apply):
    """The PAR2 repair Hook of one promote, or None. A row with test-dead stretches gets one only when
    TEST_PAR2_FILE lists it, and then a test one."""
    from . import ops
    if not (apply and os.environ.get("TIERING_PAR2_REPAIR") != "0" and row.get("nzb_path")
            and _takes(ops.promote, "repair")) or (dead and not _test_par2(row["id"])):
        return None
    from . import repair as par2_repair
    return par2_repair.Hook(db, row["id"], row["nzb_path"], ops._read_restore_nzb,
                            lambda: arts.usenet(row.get("remote_path")), test=bool(dead))


def _test_unreadable(id, path=None) -> bool:
    path = path or os.environ.get("TIERING_TEST_UNREADABLE_FILE") or TEST_UNREADABLE_FILE
    try:
        with open(path) as f:
            return json.load(f).get(id) in (True, "route")
    except (OSError, ValueError, AttributeError):
        return False


def _test_route(id, path=None) -> bool:
    """A test-unreadable row marked "route": its reads fail the same, but the real switch or release replace runs."""
    path = path or os.environ.get("TIERING_TEST_UNREADABLE_FILE") or TEST_UNREADABLE_FILE
    try:
        with open(path) as f:
            return json.load(f).get(id) == "route"
    except (OSError, ValueError, AttributeError):
        return False


class _Unreadable:
    """A reader that answers every read of the row with TestUnreadable, as a dead server would."""

    def read_range(self, remote, off, n):
        raise TestUnreadable(5, "test-unreadable row (test file)")  # EIO

    read_articles = read_range


TEST_DONOR_FILE = "/state/test-donor.json"
# Test only: rows whose page open prepares an alternative although a test donor is set. {"<row id>": true}
TEST_WARM_FILE = "/state/test-warm.json"

# Test only: a row whose lost stretch may take the other release's own pictures while TIERING_COPY_PICTURES is off. {"<row id>": true}
TEST_COPY_FILE = "/state/test-copypics.json"


def _test_donor(id, path=None):
    """The local file TEST_DONOR_FILE (or TIERING_TEST_DONOR_FILE) names for row `id`:
    {"<row id>": "<path>"}, a live test's release to rebuild from in place of a search, so a smoke of
    what the viewer sees needs no indexer. No file, a bad file, no entry or no such file: None."""
    path = path or os.environ.get("TIERING_TEST_DONOR_FILE") or TEST_DONOR_FILE
    try:
        with open(path) as f:
            p = json.load(f).get(id)
        return p if isinstance(p, str) and os.path.isfile(p) else None
    except (OSError, ValueError, AttributeError):
        return None


class _LocalReader:
    """A local file read the way the live stitch reads a release (size, read_range)."""

    def size(self, remote):
        return os.path.getsize(remote)

    def read_range(self, remote, off, n):
        with open(remote, "rb") as f:
            f.seek(off)
            return f.read(n)


class _HeldCopy:
    """A test row's reader. While its test runs (a test-hold, test-dead or test-unreadable entry) it reads Usenet,
    which is what the test is about; after that the local copy the setup kept, so that a played test file is not
    downloaded whole. The promote still checks every chunk's hash: a stretch asked for again was wrong, so it comes
    from Usenet."""
    BPS = 12e6  # paced, one read at a time: the copy is on the library file's own disk, and people watch from it

    def __init__(self, inner, row, urgent=None, sleep=time.sleep):
        self.inner, self.id, self.size_, self.sleep, self.mu = inner, row["id"], row.get("size"), sleep, threading.Lock()
        self.urgent, self.given = urgent, set()

    def read_range(self, remote, off, n):
        if off not in self.given and not (_test_hold(self.id) or _test_dead(self.id) or _test_dead(self.id + ":own") or _test_unreadable(self.id)):
            try:
                with open(os.environ.get("TIERING_TEST_HOLDCOPY_FILE") or TEST_HOLDCOPY_FILE) as f:
                    path = json.load(f)[self.id]["hold_path"]
                if os.path.getsize(path) == self.size_:
                    with self.mu:
                        b = _LocalReader().read_range(path, off, n)
                        if not ops._hot(self.urgent):  # nobody waits for this file
                            self.sleep(len(b) / self.BPS)
                    if len(b) == n:
                        self.given.add(off)
                        return b
            except (OSError, ValueError, KeyError, TypeError):
                pass  # no usable copy: Usenet
        return self.inner.read_range(remote, off, n)

    def __getattr__(self, k):
        return getattr(self.inner, k)


class _ZeroRanges:
    """A reader that answers zeros inside `spans`, as AltMount does for articles that are gone.
    Everything else goes to the real reader."""

    def __init__(self, inner, spans, only=None):
        self.inner, self.spans, self.only = inner, spans, only  # only: gone from this copy alone, not from its twins

    def read_range(self, remote, off, n):
        if self.only not in (None, remote):
            return self.inner.read_range(remote, off, n)
        try:
            b = self.inner.read_range(remote, off, n)
        except Exception:  # noqa: BLE001  # nothing answers: a range marked gone needs no real bytes, every other one does
            if not any(lo <= off and off + n <= hi for lo, hi in self.spans):
                raise
            b = bytes(n)
        return self._zero(b, off)

    def read_articles(self, remote, off, n):  # the articles of a test-dead stretch are gone too
        b = self.inner.read_articles(remote, off, n)
        return None if b is None else b if self.only not in (None, remote) else self._zero(b, off)

    def _zero(self, b, off):
        for lo, hi in self.spans:
            a, z = max(lo, off), min(hi, off + len(b))
            if a < z:
                b = b[:a - off] + bytes(z - a) + b[z - off:]
        return b

    def __getattr__(self, k):
        return getattr(self.inner, k)


class _Paced:
    """A promote's reader, asking `pacing` for every read from the providers (AltMount's and the direct one):
    the speed of a file somebody watches is limited to the viewers' line, everything else shares the lower one and
    gives way. Without `urgent` (a by-hand command) nothing is limited."""

    def __init__(self, inner, urgent=None):
        self.inner, self.urgent = inner, urgent

    def _ask(self, n):
        if self.urgent is not None:
            pacing.ask(n, lambda: ops._hot(self.urgent))

    def read_range(self, remote, off, n):
        self._ask(n)
        return self.inner.read_range(remote, off, n)

    def read_articles(self, remote, off, n):
        self._ask(n)
        return self.inner.read_articles(remote, off, n)

    def __getattr__(self, k):
        return getattr(self.inner, k)


class _Articles:
    """The reader, plus read_articles(remote, off, n): the posted file's bytes read straight from the
    providers (usenet_read, CRC-checked), with zeros where no provider has an article (as AltMount
    serves it), or None when that cannot be told (a packed upload, no provider, a link down). The
    promote settles a chunk that hashed wrong with it at once, not by re-reads after pauses.
    `nzbs`: {remote path: its NZB file}; `read_nzb`: ops._read_restore_nzb."""

    def __init__(self, inner, nzbs, size, read_nzb):
        self.inner, self.nzbs, self.size, self.read_nzb = inner, nzbs, size, read_nzb
        self.files: dict = {}
        self.mu = threading.Lock()

    def _files(self, remote):
        with self.mu:
            if remote not in self.files:
                ur = importlib.import_module(f"{__package__}.usenet_read")
                nntp = importlib.import_module(f"{__package__}.nntp_stat")
                fs = []
                try:
                    raw = self.read_nzb(self.nzbs[remote]) if self.nzbs.get(remote) else None
                except (OSError, EOFError):
                    raw = None
                pcs = [pc for pc in (nntp.ProviderCfg.from_env(n) for n in ("primary", "secondary")) if pc]
                if raw and pcs:  # one reader over both: an article one provider lacks comes from the other
                    fs.append(ur.UsenetFile(raw, pcs[0], self.size, alts=pcs[1:], priority=True))
                self.files[remote] = fs
            return self.files[remote]

    def usenet(self, remote):
        """The row's UsenetFile (both providers), or None: no NZB or no provider."""
        return (self._files(remote) or [None])[0]

    def read_articles(self, remote, off, n):
        ur = importlib.import_module(f"{__package__}.usenet_read")
        for f in self._files(remote):  # AltMount reads an article from whichever provider has it
            try:
                return f.read(off, n)
            except (ur.ArticleMissing, ur.Damaged):  # whole on no provider: zeros for the articles really gone, not the range
                try:
                    return f.read(off, n, lenient=True)
                except ur.CannotTell:
                    pass
            except ur.CannotTell:
                pass
        return None

    def close(self):
        with self.mu:
            for fs in self.files.values():
                for f in fs:
                    f.close()

    def __getattr__(self, k):
        return getattr(self.inner, k)


def raise_alert(cfg, now, kind, id, **detail):
    """One alert: the log, the alerts file, the channel (the digest and a push) and escalation."""
    rec = {"ts": now, "kind": kind, "id": id, **detail}
    log.error("ALERT %s id=%s %s", kind, id, json.dumps(detail, sort_keys=True, default=str))
    try:
        with open(cfg.alerts, "a") as fh:
            fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
    except OSError as e:
        log.error("cannot write alerts file: %s", type(e).__name__)
    ch = cfg.alert_channel
    if ch is not None:
        ch.deliver(kind, id, detail)
    escalate.note_alert(kind, detail)  # off unless ESCALATION_* is set; never raises


def _live_stitch(cfg):
    """A LiveStitch for one promote, or None when it is off (TIERING_LIVE_STITCH=0, or a test
    qualify factory)."""
    if os.environ.get("TIERING_QUALIFY_FACTORY") or os.environ.get("TIERING_LIVE_STITCH") == "0":
        return None
    return LiveStitch(cfg)


class LiveStitch:
    """The live stitch for one promote (livestitch.Rescue): when a stretch of the middle is in
    no copy at all and someone watches, a release of the same cut (substitute.choose: searched,
    imported and probed like a background replace) is re-encoded into the original's layout
    there. The pick runs in the rescue's thread on a connection of its own. `release()`, after
    the promote finished, drops the imports it made from AltMount."""

    def __init__(self, cfg):
        self.cfg, self.used, self.d = cfg, [], None
        self.ids: dict = {}  # remote -> the message-ids of its NZB, to skip it when it failed

    def _alert(self, kind, **detail):
        try:
            raise_alert(self.cfg, time.time(), kind, self.id, **detail)
        except Exception as e:  # noqa: BLE001  # a lost alert never stops the rebuild
            log.warning("live stitch alert %s not sent: %s", kind, type(e).__name__)
        try:  # the row's own record too: the lost-pieces log is built from events, not from alerts
            from . import state as st
            db = st.open_existing_db(self.cfg.db)
            try:
                st.log_event(db, self.id, kind, detail)
            finally:
                db.close()
        except Exception as e:  # noqa: BLE001
            log.warning("live stitch event %s not written: %s", kind, type(e).__name__)

    def _deps(self):
        if self.d is None:
            from . import wiring
            self.d = wiring.substitute_deps(self.cfg, live=True)
        return self.d

    def pick(self, remote=None, skip=()):
        from . import livestitch
        from . import state as st
        from . import substitute as sub
        donor = _test_donor(self.id)
        if donor and donor not in skip:  # it failed (it holds only the test's own stretch): a real one, as for any file
            log.warning("live stitch of %s: TEST, rebuilding from a local file (%s)", self.id[:8],
                        os.environ.get("TIERING_TEST_DONOR_FILE") or TEST_DONOR_FILE)
            return _LocalReader(), donor
        d = self._deps()
        if remote:
            try:
                d.reader.size(remote)
                if remote not in self.used:
                    self.used.append(remote)  # dropped from AltMount with the rest after the promote
                return d.reader, remote
            except Exception as e:  # noqa: BLE001  # gone from AltMount: pick again
                log.warning("live stitch: the stored release cannot be read (%s); picking again",
                            type(e).__name__)
        t0 = time.monotonic()
        db = st.open_existing_db(self.cfg.db)
        try:
            row = st.get(db, self.id) or self.row
            w = sub.take_warm(db, self.id, d, skip=skip, wait=WARM_WAIT_S)  # one prepared at the page open or the play start
            if w:
                log.info("live stitch of %s: the prepared release %s is taken (%.0f s)", self.id[:8], w.get("title") or "?",
                         time.monotonic() - t0)
                try:
                    self.ids[w["remote"]] = frozenset(d.ids_of(d.read_nzb(w["path"])))
                except Exception:  # noqa: BLE001  # unreadable: a later pick cannot skip it by its articles
                    log.warning("live stitch of %s: the prepared release's message-ids are unreadable", self.id[:8])
                self.used.append(w["remote"])
                self._warm_next(row)
                return d.reader, w["remote"]
            log.info("live stitch of %s: picking a release to rebuild from%s%s", self.id[:8],
                     " (the backup list first)" if row.get("nzb_path2") else "",
                     f" (not the {len(skip)} that failed)" if skip else "")
            avoid = frozenset().union(*(self.ids.get(r, ()) for r in skip))
            for _ in range(len(skip) + 1):
                res = sub.choose(db, row, d, apply=True, avoid=avoid)
                if not res.get("ok") or res.get("remote") not in skip:
                    break
                # a release that failed, picked again: its message-ids were unknown (one resumed after a
                # restart, or unreadable then); now they are known, and the next pick skips it
                try:
                    ids = frozenset(d.ids_of(res["nzb"]))
                except Exception:  # noqa: BLE001
                    ids = frozenset()
                if not ids or ids <= avoid:
                    raise livestitch.RescueError("the only release left to rebuild from already failed")
                self.ids[res["remote"]] = ids
                avoid |= ids
            else:
                raise livestitch.RescueError("every release left to rebuild from already failed")
        finally:
            db.close()
        took = time.monotonic() - t0
        if not res.get("ok") or not res.get("remote"):
            why = "; ".join(f"{k} ({n})" for k, n in (res.get("why") or {}).items())
            for r in res.get("rejected") or []:
                log.info("live stitch of %s: not taken: %s: %s", self.id[:8], r.get("title") or "?", r.get("why"))
            raise livestitch.RescueError(f"no release to rebuild from after {took:.0f} s: {res.get('reason')}"
                                         + (f" (dropped: {why})" if why else ""))
        log.info("live stitch of %s: picked %s (%s) in %.0f s", self.id[:8], res.get("title") or "?",
                 res.get("source"), took)
        self.used.append(res["remote"])
        try:
            self.ids[res["remote"]] = frozenset(d.ids_of(res["nzb"]))
        except Exception:  # noqa: BLE001  # unreadable: a later pick cannot skip it by its articles
            log.warning("live stitch of %s: the picked release's message-ids are unreadable", self.id[:8])
        self._warm_next(row)
        return d.reader, res["remote"]

    def _warm_next(self, row):
        """The next backup is prepared while this release is in use: when it turns out bad the next pick finds one ready."""
        from . import state as st
        from . import substitute as sub

        def run():
            try:
                db = st.open_existing_db(self.cfg.db)
                try:
                    d = self._deps()
                    sub.warm(db, row, d, avoid=frozenset().union(*self.ids.values()))
                    if (rec := sub._one(db, sub.WARM_KEY, self.id)) and rec.get("remote") in self.used:
                        sub._del(db, sub.WARM_KEY, self.id)  # after a restart the ids of the release in use are unknown: this is it; its import stays
                finally:
                    db.close()
            except Exception as e:  # noqa: BLE001  # only a head start
                log.warning("live stitch of %s: the next release was not prepared (%s)", self.id[:8], type(e).__name__)
        threading.Thread(target=run, daemon=True).start()

    def started(self):
        """The first stretch is taken (the first sign, minutes before the viewer reaches it). Not
        at the pick: that may start early, for a chunk that then reads right after all."""
        self._alert("live_rebuild_started",
                    why="a stretch of a file being watched is on no Usenet copy: rebuilding it "
                        "from another release ahead of the viewer")

    def make(self, row, stub, fpath, chunk_size, n_chunks, want):
        from . import livestitch
        self.id, self.row = row["id"], dict(row)
        box = []  # the rescue, for its error alert (it may fail before the name below is bound)
        r = livestitch.Rescue(row, stub, fpath, chunk_size, n_chunks, self.pick, want,
                              on_take=self.started,
                              # the ffmpegs that hold it are the rebuild's own: a player's reads come through tierfs
                              # a class test proves the encode: its rows take no copied pictures, unless the test is about them
                              pictures=lambda: copied.on() and not _test_row(row["id"]) or _test_hold(row["id"], TEST_COPY_FILE),
                              alone=lambda: not ops.scan_open_holders(stub, ignore_comm=("ffmpeg", "ffprobe")),
                              on_hold=lambda why: self._alert("live_rebuild_held", reason=livestitch._why(why, 500)),
                              on_error=lambda e: self._alert(
                                  "live_rebuild_failed", reason=livestitch._why(f"{type(e).__name__}: {e}", 500),
                                  releases=len(box[0]._tried) + 1 if box else None,
                                  tries=box[0].failures[-12:] if box else None))
        box.append(r)
        return r

    def release(self, db):
        from . import substitute as sub
        try:
            sub.drop_warm(db, self.id, self._deps())  # the prepared next release, if it was not needed
        except Exception as e:  # noqa: BLE001  # the ttl sweep drops it
            log.warning("live stitch: a prepared release was not dropped (%s)", type(e).__name__)
        if not self.used:
            return
        try:
            for job, rec in list(sub._imports(db).items()):
                if rec.get("remote") in self.used:
                    sub._refuse_import(db, self._deps(), job)
        except Exception as e:  # noqa: BLE001  # the sweep retries refused ones
            log.warning("live stitch: imports not dropped (%s)", type(e).__name__)


def load_deps(cfg: Config, short_lived: bool = False) -> Deps:
    """Wire the real modules. Imported here so the runner imports without them.
    `short_lived`: a by-hand command that ends soon; a substitute it makes leaves its hash
    build to the runner."""
    from . import altmount, ops, stitch
    from . import state as st

    reader = altmount.WebDavReader()
    reads = bgreads.ReadCounter(cfg.db, cfg.max_bg_reads)
    begin = pagestart.Store(os.path.join(os.path.dirname(os.path.abspath(cfg.db)), "page-start")) \
        if not short_lived else None

    def articles(row):
        return _Articles(reader, {row.get("remote_path"): row.get("nzb_path"), **{r: n for r, n in twins(row) if r}},
                         int(row.get("size") or 0), ops._read_restore_nzb)

    def page_start(row, play_ms, stop):
        begin.sweep()
        if row is None:
            return None
        dead, arts = _test_dead(row["id"]), articles(row)
        try:
            return begin.fetch(row, _ZeroRanges(arts, dead) if dead else arts, cfg.manifests, play_ms, stop)
        finally:
            arts.close()

    def promote(db, row, apply, want=None, urgent=None, pause=None, stop=None):
        if apply:
            reads.note()  # a whole-file read for a viewer: counted, never refused
        kw = {k: v for k, v in (("want", want), ("urgent", urgent), ("pause", pause), ("stop", stop))
              if v is not None and _takes(ops.promote, k)}
        rescue = _live_stitch(cfg) if apply else None
        if rescue is not None:
            kw["rescue"] = rescue.make
        dead = _test_dead(row["id"])
        if dead:
            log.warning("promote %s: TEST, %d stretch(es) read as gone (%s)", row["id"], len(dead),
                        os.environ.get("TIERING_TEST_DEAD_FILE") or TEST_DEAD_FILE)
        arts = _Paced(articles(row), urgent)
        arts = pagestart.Reader(arts, begin, row["id"]) if begin is not None else arts
        rd = _HeldCopy(arts, row, urgent) if _test_holdcopy(row["id"]) else arts
        rd = _ZeroRanges(rd, dead) if dead else rd  # `dead` stays for this promote, also when the entry goes meanwhile
        if own := _test_dead(row["id"] + ":own"):
            log.warning("promote %s: TEST, %d stretch(es) of its own upload read as gone", row["id"], len(own))
            rd = _ZeroRanges(rd, own, row.get("remote_path"))
        if (rh := _repair_hook(db, row, arts, dead, apply)) is not None:
            kw["repair"] = rh
        try:
            hook = (torrent.hook_for(db, cfg.db, row) if apply and _takes(ops.promote, "torrent")
                    and (not (dead or own) or _test_par2(row["id"], want="torrent")) else None)
        except Exception as e:  # noqa: BLE001  # the promote goes on without it
            log.warning("promote %s: no torrent copy: %s: %s", row["id"], type(e).__name__, e)
            hook = None
        if hook is not None:
            hook.viewer = _viewer_pos(row)
            kw["torrent"] = hook
            rd = torrent.Dispatch(rd, hook.tr)
        if _test_unreadable(row["id"]):
            log.warning("promote %s: TEST, every read fails (%s)", row["id"],
                        os.environ.get("TIERING_TEST_UNREADABLE_FILE") or TEST_UNREADABLE_FILE)
            rd = _Unreadable()
        try:
            res = ops.promote(db, row["id"], rd,
                              apply=apply, manifest_dir=cfg.manifests, path_map=cfg.path_map, **kw)
        finally:  # in a thread: a straight read still out (ops._articles_soon) ends first, and the promote does not wait for it
            threading.Thread(target=arts.close, name="promote-articles-close", daemon=True).start()
        if rescue is not None and res.ok:
            rescue.release(db)
        return res

    def demote(db, row, apply, head_frac=None, stop=None):
        # lib_path stays the share path; ops resolves the disk path and picks the stub
        # root from TIERFS_STUB_ROOTS by st_dev.
        kw = {k: v for k, v in (("head_frac", head_frac), ("stop", stop)) if v is not None}
        return ops.demote(db, row, manifest_dir=cfg.manifests, tierfs_mount=cfg.tierfs_mount,
                          apply=apply, path_map=cfg.path_map, **kw)

    factory = os.environ.get("TIERING_QUALIFY_FACTORY") or \
        f"{__package__}.wiring:qualify_from_env"
    mod, _, fn = factory.partition(":")
    qualify = getattr(importlib.import_module(mod), fn)()
    weekly = doubt = strike = room = None
    if not os.environ.get("TIERING_QUALIFY_FACTORY"):  # a custom factory has its own clients
        wiring = importlib.import_module(f"{__package__}.wiring")
        weekly = wiring.weekly_from_env()
        doubt = wiring.doubt_from_env()
        strike = wiring.strike_from_env()
        room = wiring.room_from_env()
        if cfg.apply:
            # The clients are built on first use, so a dry run starts without Usenet set up.
            # APPLY builds them now: a missing setting stops the start, not the first demote.
            wiring.check()

    def register(db, apply):
        return importlib.import_module(f"{__package__}.register").register(db, apply)

    def open_holders(path):
        # ignore_comm=(): a tierfs reader holding the stub counts as a holder too
        return ops.scan_open_holders(path, ignore_comm=())

    def relink(db, row, mount_wait):
        return ops.relink_to_mount(db, row, cfg.tierfs_mount, path_map=cfg.path_map,
                                   mount_wait=mount_wait)

    def restore(db, row, apply, keep_name=True, stop=None):
        # the clients are built on use: a dry run and a runner that never restores need
        # neither AltMount's API key nor the arr and Plex settings
        from . import notify as notify_mod
        importer = altmount.ImportClient(reader=reader)
        if apply:
            reads.note()  # the restore reads the whole file twice for its hash: counted, never refused
        return ops.restore_from_path(db, row["id"], importer, reader, apply=apply,
                                     path_map=cfg.path_map, keep_name=keep_name,
                                     notify=notify_mod.notify_from_env(),
                                     tierfs_mount=cfg.tierfs_mount or None,
                                     stat_nzb=None if os.environ.get("TIERING_QUALIFY_FACTORY")
                                     else stat_nzb,
                                     fix_nzb=None if os.environ.get("TIERING_QUALIFY_FACTORY")
                                     else fix_nzb, stop=stop)

    def stat_nzb(path):
        # qualify's own check of a restore candidate: every article on every provider. A custom
        # qualify factory has its own clients, so there the restore skips it.
        qmod = importlib.import_module(f"{__package__}.qualify")
        c = importlib.import_module(f"{__package__}.wiring").clients()
        return qmod.stat_status(path, qmod.present(
            (("secondary", c.stat_secondary), ("primary", c.stat_primary))))

    def _providers():
        qmod = importlib.import_module(f"{__package__}.qualify")
        c = importlib.import_module(f"{__package__}.wiring").clients()
        return qmod, qmod.present((("secondary", c.stat_secondary), ("primary", c.stat_primary)))

    def stat_each(path):
        # the same check per provider ({label: {status, missing_ids}}): an article missing on one
        # provider and present on the other is a readable copy, and two providers each lacking a
        # different article read every article from the other one: not a lost one
        qmod, provs = _providers()
        return qmod.stat_detail(path, provs)

    def stat_both(path):
        return importlib.import_module(f"{__package__}.wiring").clients().stat_primary.whole_on_each(path)

    def stat_pool(ids):
        r = importlib.import_module(f"{__package__}.wiring").clients().stat_primary.check_ids(ids, both=True)
        return r.get("why") or r["missing"]  # a word when too many articles only one provider claims

    def seams(db, id, room):
        from . import substitute
        return substitute.add_seams(db, id, reader, cfg.manifests, room)

    def stat_ids(ids):
        qmod, provs = _providers()
        return qmod.stat_ids(ids, provs)

    def fix_nzb(raw):
        # a RAR set whose labels disagree with its volume headers: read the headers from the
        # provider and put the volumes in true order (unchanged unless every header reads)
        nntp = importlib.import_module(f"{__package__}.nntp_stat")
        nzo = importlib.import_module(f"{__package__}.nzb_order")
        return nzo.provider_fix(nntp.ProviderCfg.from_env("primary"))(raw)

    def recheck(db, row, offset):
        # the pauses qualify waits out an AltMount fault with; the first read is at once
        qmod = importlib.import_module(f"{__package__}.qualify")
        return ops.recheck_chunk(row, reader, offset, cfg.manifests,
                                 pauses=(0.0, *qmod.HASH_FAULT_PAUSES))

    def recheck_verdict(db, row, offset):
        qmod = importlib.import_module(f"{__package__}.qualify")
        return ops.recheck_chunk_verdict(row, reader, offset, cfg.manifests,
                                         pauses=(0.0, *qmod.HASH_FAULT_PAUSES))

    confirm_exact = None
    if not os.environ.get("TIERING_QUALIFY_FACTORY"):
        def confirm_exact(db, row):
            from . import lostcheck
            importer = altmount.ImportClient(reader=reader)
            return lostcheck.confirm(db, row, state=st, reader=reader, importer=importer,
                                     manifest_dir=cfg.manifests, stat_nzb=stat_each,
                                     stat_ids=stat_ids,
                                     recheck=recheck_verdict, read_nzb=ops._read_restore_nzb)

    substitute = None
    if not os.environ.get("TIERING_QUALIFY_FACTORY"):
        def substitute(db, row, apply, keep_name=True, plex_idle=None, head_min_s=None):
            # clients and the substitute's deps are built on use, like restore's
            from . import substitute as sub
            d = wiring.substitute_deps(cfg, short_lived=short_lived)
            if head_min_s is not None and hasattr(d, "head_min_s"):
                d.head_min_s = head_min_s
                d.page_open = True
            if plex_idle is not None and hasattr(d, "plex_idle"):
                d.plex_idle = plex_idle  # asked again by the build before the swap is committed
            return sub.make_restore(d)(db, row, apply, keep_name)

    prove_backup = None
    if not os.environ.get("TIERING_QUALIFY_FACTORY"):
        def prove_backup(db, row, path, donor=False):
            from . import substitute as sub
            return sub.prove_backup(db, row, dataclasses.replace(wiring.substitute_deps(cfg), donor=donor), path)

    hash_resume = None
    if not os.environ.get("TIERING_QUALIFY_FACTORY"):
        def hash_resume(db, id):
            from . import substitute as sub
            return sub.hash_build(db, id, wiring.substitute_deps(cfg))

    swap_recover = settle_plex = settle_arr = original_held = swap_original = None
    if not os.environ.get("TIERING_QUALIFY_FACTORY"):
        def swap_recover(db):
            from . import substitute as sub
            if not sub.journal_all(db):
                return None  # nothing journaled: no clients are built
            return sub.recover_swaps(db, wiring.substitute_deps(cfg))

        def settle_plex(db):
            from . import substitute as sub
            if not sub.plex_all(db):
                return None
            return sub.settle_plex(db, wiring.substitute_deps(cfg))

        def settle_arr(db):
            from . import substitute as sub
            if not (sub.arr_all(db) or sub.undo_all(db)):
                return None
            return sub.settle_arr(db, wiring.substitute_deps(cfg))

        def original_held(db, id):
            from . import substitute as sub
            return sub.original_held(db, id)

        def swap_original(db, id):
            from . import substitute as sub
            return sub.swap_original(db, id)

    arrs = altmount_ok = None
    if not os.environ.get("TIERING_QUALIFY_FACTORY"):
        arrs = _arrs_from_env(cfg)
        altmount_ok = wiring.altmount_ok_from_env()

    def fill_marker(db, id, terminal, offset=0, recheck=None):
        return ops.sync_fill_failed(db, cfg.manifests, id, terminal, offset, recheck)

    def repair_exact(db, row, lib, tmp, want, ranges=()):
        from . import repair as par2_repair
        arts = _Articles(reader, {row.get("remote_path"): row.get("nzb_path")}, int(row.get("size") or 0),
                         ops._read_restore_nzb)
        try:
            h = par2_repair.Hook(db, row["id"], row["nzb_path"], ops._read_restore_nzb,
                                 lambda: arts.usenet(row.get("remote_path")))
            stats = ranges and h.restore_own(lib, ops.CHUNK_SIZE, tmp, want, ranges)
            if not stats:
                arts.close()  # a new reader: this one remembers what failed and which provider was down
                arts.files.clear()
                stats = h.restore(lib, int(row["size"]), ops.CHUNK_SIZE, tmp, want)
            return (h, stats) if stats else None
        finally:
            arts.close()

    def grab(db, id):
        return ops.grab_lock(db, id)

    def id_lock(db, id):
        return ops._id_lock(db, id)

    return Deps(st, promote, demote, qualify, _http_gate(cfg), register, weekly,
                open_holders=open_holders, arrs=arrs, altmount_ok=altmount_ok,
                relink=relink, restore=restore, recheck=recheck, substitute=substitute,
                prove_backup=prove_backup, hash_resume=hash_resume, swap_recover=swap_recover, settle_plex=settle_plex,
                settle_arr=settle_arr, original_held=original_held, swap_original=swap_original, fill_marker=fill_marker, grab=grab,
                id_lock=id_lock, confirm_exact=confirm_exact, doubt=doubt, strike=strike, room=room,
                stat_ids=stat_ids if confirm_exact is not None else None,
                page_opens=plex_watch.page_opens if weekly is not None else None,
                page_start=page_start if begin is not None else None,
                rebuild_blockers=stitch.rebuild_blockers if cfg.rebuild_gate else None,
                repair_exact=repair_exact, stat_each=stat_each, stat_both=stat_both, stat_pool=stat_pool, seams=seams)


# --------------------------------------------------------------------------
# tierfs bad_chunk and slot_timeout events


class BadChunkScanner:
    """Tails the tierfs event file (and rotated copies on the first look or
    after a rotation) for `bad_chunk`, `slot_timeout` and `want` events."""

    def __init__(self, path):
        self.path, self.ino, self.pos = path, None, 0

    @staticmethod
    def _read(p, start):
        try:
            with open(p, "rb") as fh:
                fh.seek(start)
                data = fh.read()
        except OSError:
            return [], start
        cut = data.rfind(b"\n") + 1
        out = []
        for line in data[:cut].splitlines():
            try:
                e = json.loads(line)
                if e.get("ev") in ("bad_chunk", "slot_timeout", "want") and e.get("id"):
                    out.append({"ev": e["ev"], "id": str(e["id"]),
                                "ts": float(e.get("ts") or 0), "offset": e.get("offset")})
            except (ValueError, TypeError, AttributeError):
                continue
        return out, start + cut

    def scan(self):
        if not self.path:
            return []
        try:
            s = os.stat(self.path)
        except OSError:
            return []
        out = []
        if self.ino != s.st_ino or s.st_size < self.pos:
            try:  # one rotation since the last look: `.1` is the file this was reading
                same = self.ino is not None and os.stat(f"{self.path}.1").st_ino == self.ino
            except OSError:
                same = False
            if same:  # only its unread end: the rest was handled, and 64 MiB files are not read again
                out += self._read(f"{self.path}.1", self.pos)[0]
            else:
                for i in (3, 2, 1):
                    out += self._read(f"{self.path}.{i}", 0)[0]
            self.ino, self.pos = s.st_ino, 0
        ev, self.pos = self._read(self.path, self.pos)
        return out + ev


# --------------------------------------------------------------------------
# the runner


class Runner:
    def __init__(self, cfg: Config, deps: Deps, clock=time.time, sleep=time.sleep):
        self.cfg, self.deps, self.clock, self.sleep = cfg, deps, clock, sleep
        self.state = deps.state
        self.reads = bgreads.ReadCounter(cfg.db, cfg.max_bg_reads, clock=clock)
        self.stop = threading.Event()
        self.mu = threading.Lock()
        self.promote_todo: deque = deque()
        self.demote_todo: deque = deque()
        self._dev_cache: dict = {}  # directory -> st_dev, for the per-disk demote key
        self.promote_running: set = set()
        self.promote_workers = 0
        self.demote_workers = 0
        self.demote_cv = threading.Condition(self.mu)  # a demote ended or the queue changed
        self.demote_busy: dict = {}  # disk key -> demotes running on it (no zero entries)
        self.demote_taken: set = set()  # ids a worker holds: a pass may queue them again, none may take them twice
        self.demote_reserved: dict = {}  # id -> size of a started demote, counted against the night's cap
        self._start_mu = threading.Lock()  # one worker at a time checks the cap and reserves
        self.threads: list = []
        self._threads_mu = threading.Lock()  # _spawn runs on several threads (the lost pass starts a restore)
        self._rows: dict = {}
        self.retry_after: dict = {}
        self.desired_rks: set = set()
        self.live_rks: set = set()  # rating keys with a Plex session right now
        self.complete = False
        self.last_block: str | None = None  # the demote skip reason last logged
        self.pending_bad: dict = {}
        self.rechecking: set = set()  # ids whose bad chunk is being read again
        self.slot_alerted: set = set()  # (night start, id)
        self.ops_alerted: set = set()  # (kind, id), once per id, ever
        self.guard_alerted: set = set()  # arr_guard names alerted as unmatched, once per process
        self.busy_since: dict = {}  # id -> (first, last) time a promote or demote found its lock held (until it does not)
        self.swap_stuck = None  # new id -> (first seen, alerted) of the swaps the journal cannot finish or undo
        self.dry_switched: set = set()  # ids whose dry-run auto switch was logged (once per process)
        self.hash_resumed: set = set()  # ids whose pending hash build was resumed (once per process)
        self.hash_fails: dict = {}  # id -> stopped hash builds this process
        self.hash_retry_at: dict = {}  # id -> not before (clock), after a stopped hash build
        self.hash_waiting: set = set()  # never hashed ids whose promote waits for a viewer (logged once)
        self.switching: set = set()  # ids with an automatic live switch running
        self.grabbing: dict = {}  # id -> switches, substitutes and restores at work on it (no marker meanwhile)
        self.marker_seen: dict = {}  # id -> (terminal, fill file stat) when the marker was last synced
        self.want_checked: dict = {}  # id -> when a want inside the spacing last had its marker checked
        self.restore_tried: set = set()  # ids the auto restore has tried (once per id and process)
        self.unsure_retry: dict = {}  # id -> (night start, qualify tries, not before): nzb_/import_unsure retries
        self.orphan_logged: set = set()  # (id, what): orphan cleanup notes, logged once per id
        self._seed_alerted()
        self.demote_running: set = set()
        self.fails: dict = {}  # id -> failures in a row
        self.needs_open: set = set()  # keys of the items open on the needs-you page (the poll fills it after a restart)
        self.needs_since = clock()
        self.needs_polled, self.needs_running = float("-inf"), set()
        self.worker_deaths = 0
        self.promote_started: dict = {}  # id -> start time of a running promote
        self.flagged: set = set()  # ids a weekly_flag event asked to promote
        self.swap_first: set = set()  # fully remote files whose flagged promote ends for a swap
        self.replacing: set = set()  # ids a background replace is working on
        self.short_running = False  # the night's short starts are being made
        self.ends_next = 0.0  # no cue-aligned ends are fetched before this: there was no room for them
        self.first_mass: set = set()  # files that lacked a first minute in a night with too many of them (_first_minutes)
        self.night_swaps: set = set()  # ids a check swaps for a backup (running or waiting for a viewer): no promote meanwhile
        # id -> {lr, info, why, until, next, pause, busy}: a page-open swap that waits for the viewer to leave (kv page_wait:<id>)
        self.page_wait: dict = {}
        self.stitching: set = set()  # ids a stitched-file follow-up is working on
        self._repair_mu = threading.Lock()  # exact repairs run one at a time: each reads and writes a whole file
        self.nzb_miss: dict = {}  # id -> when qualify found no exact NZB for it (kept in kv)
        self.nzb_ahead: dict = {}  # id -> [size, mtime_ns, when] of a file whose nzb step was done ahead (kept in kv)
        self.serving = False  # run_forever with apply: only there may demotes start in the daily break
        self._watch_mu = threading.Lock()  # one question to Plex at a time (not self.mu)
        self._watch_cache: tuple = (None, "")
        self._watch_said = None
        self.kv_mu = threading.Lock()  # _kv_set_copy: snapshot and write in order
        self.exact_names: dict = {}  # id -> (when, release name or None) of an admitted movie (_exact_row)
        self.exact_mu = threading.Lock()
        self.arr_index: tuple = (-1e18, {})  # (when, {share path: (radarr, movie id)})
        self.tor_index: tuple = (-1e18, {})  # (when, {size: names}) of the kept .torrent files
        self.season_waiting: collections.Counter = collections.Counter()
        self.ahead_ids: list = []  # the next files in line (plan order), for the look-ahead
        self.ahead_hold = 0.0  # the look-ahead asks no indexer before this
        self.ahead_retry: dict = {}  # id -> not before: a file the look-ahead could not settle
        self.restore_miss: dict = {}  # id -> when qualify found no restore path for it (kept in kv)
        self.par2_miss: dict = {}  # id -> [when, size, mtime_ns] of an L its PAR2 could not prove (kept in kv)
        self.damaged: dict = {}  # id -> [size, mtime_ns] of an L qualify found damaged (kept in kv)
        self.ops_seq = 0  # last events row read for alerts
        self.flag_seq = 0  # last events row read for weekly flags
        self.want_last: dict = {}  # id -> start of the last wanted attempt (kept in kv)
        self.want_off: dict = {}  # id -> newest offset a player waits at
        self.reader_stub: dict = {}  # id -> stub path of a running promote (for the open-reader check)
        self.test_marked: dict = {}  # id -> the test marks a running promote started with
        self.reader_seen: dict = {}  # id -> (time, a reader holds the stub open)
        self.played_devs: tuple = (0.0, frozenset())  # (time, disks) a live Plex session plays from, set each pass
        self.promote_dev: dict = {}  # id -> disk of a running promote
        self.promote_key: dict = {}  # id -> the demote key of the disk a planned promote writes to
        self.ahead_holding: set = set()  # ids that hold ahead_slot: the only unwatched promotes that hold a disk
        self.ahead_idle: set = set()  # unwatched promotes refused for room or waiting for the slot: they hold no disk
        self.ahead_first: set = set()  # ids of this plan's next-episode promotes (and on-deck ones): they go first
        self.ahead_first_n = 0  # next-episode promotes waiting for the slot: the running unwatched one gives way
        self.ahead_slot = threading.Lock()  # one promote nobody watches at a time (the speed limit is shared anyway)
        self.paced: dict = {}  # id -> when a promote last read from a disk someone plays from
        self.watched: dict = {}  # id -> last want or live-session sighting: its promote goes first, wide
        self.asked: dict = {}  # id -> the same and page opens; a promote's end does not take it away (`_asked_for`)
        self.warming: set = set()  # rows whose alternative is being prepared (substitute.warm)
        self.page_fix: set = set()  # lost files whose play screen was opened: their promote rebuilds with no viewer yet
        self.open_since: dict = {}  # id -> [first seen open, last seen open], until it is seen closed or a want comes (_open_idle)
        self.durations: dict = {}  # id -> play time in ms, from Plex (sets the head)
        self.tail_events: list = []  # bad_chunk and slot_timeout events for the pass
        self.follow_mu = threading.Lock()
        self.weekly_last = 0.0
        self.weekly_running = False
        self.silent_last: set = set()  # the Usenet providers that did not answer at the last nightly check
        self.weekly_trouble = None  # "" = the running check found nothing yet; a reason = it did; None = it cannot say
        self.weekly_tried = False
        self.weekly_retry_at = 0.0
        self.check_mu = threading.Lock()  # one scheduled integrity check at a time (a page open's check runs beside it)
        self.page_q: collections.OrderedDict = collections.OrderedDict()  # rating key -> when it opened
        self.page_wake = threading.Event()
        self.page_top = self.page_now = None  # the page opened last; the one whose articles are being asked for
        self.play_told: dict = {}  # rating key -> when its play was last passed on
        self._redl = None  # redownload.Redownload, built on first use
        self._redl_mu = threading.Lock()  # one build, from the main loop or a thread
        self._lost_running = False  # a lost pass (confirming, restoring, acting) is running
        self.restore_running: set = set()  # ids a lost-row restore thread works on
        self.lost_hold: set = set()  # ids waiting for a re-download: no promote starts for them
        self.history_ok = True
        self.atime_last = None  # when whole files were last checked for a read
        self.atime_mu = threading.Lock()
        self.reading: set = set()  # ids this runner is reading itself (qualify, offload)
        self.own_read: set = set()  # of those, the ones whose file was really read
        self.read_failed: set = set()
        self.arr_import_next = 0.0  # earliest next read of the arrs' queues for imports
        self.history_alerted: set = set()  # night starts
        self._loaded = False
        self.slot_timeouts = 0  # seen this pass
        self.register_state = {"start": None, "ok": False, "tries": 0, "retry_at": 0.0}
        self.register_ok_ts = 0.0  # last good register, any time of day
        self.req_active: dict = {}  # row id -> request name, while queued or running
        self.req_rows: dict = {}  # request name -> {id: {"state", "why", "ts"}}
        self.req_night = {"start": 0.0, "bytes": 0, "failed": False, "tried": []}  # the requests' own night, never saved
        self.req_registering = False
        self.req_reg_retry = 0.0
        self.last_req_block = ""
        self.skipped_paths: set = set()
        self.disk: dict = {}
        self.disk_key: dict = {}  # id -> what its demote reads from (set with self.disk, once per pass)
        self.scanner = BadChunkScanner(cfg.events)
        self._db = None
        self.night = self._load_night()
        # tried by an earlier process: an offload its kill left half done is still resumed, once
        self.resume_ok = set(self.night.get("tried", ()))
        self.last_pass = None
        self.last_ok = None
        self.passes = 0
        self.errors = 0
        self.mount_dead = False  # the tierfs mount answered an I/O error; one alert per outage
        self.bg_alert_day = None  # the day the background budget alert was last raised
        self.counts: dict = {}
        # refused from the start, not only from the first pass: no allowlist was read
        self.only_blocked = cfg.only_unset or bool(cfg.only_spec and not cfg.only_paths)
        self._gone_verdict: dict = {}  # id -> the arrs' last answer for a row whose L is missing
        self._gone_due: list = []
        self._gone_overdue = 0  # rows this pass whose L has been missing past the grace, asked or not
        self._gone_cache = None
        self.want_locate_next: dict = {}  # id -> earliest next arr lookup a want may start
        self.want_locate_log: deque = deque()  # when the recent want lookups ran (the hourly cap)
        self.orphan_ask_next: dict = {}  # id -> when a GONE row's stub is asked about in the arrs again
        self.gone_next: dict = {}  # id -> when its missing L is looked up in the arrs again
        self.only_follow: dict = {}  # path -> allowlist entry it descends from (state.note_only_follow)
        self.replacing: set = set()  # rows a slow replacement is still loading for (slowpull.open_rows)
        self.two_names: set = set()  # ids the pass would offload but for a second hard link (seededout)
        self.heartbeat_path = cfg.db + ".heartbeat"
        self.classgate = classgate.ClassGate(
            cfg.path_map, lambda i: bool(self.test_marked.get(i, {}).get("row") or _test_row(i))
        ) if cfg.class_offload and cfg.rebuild_gate else None  # needs the rebuild gate: no gate, no classes
        self.plexdone = plexdone.PlexDone(cfg.plex_db_dir) if cfg.plex_db_dir else None

    # ---- small helpers

    def _may_demote(self, row) -> bool:
        """The TIERING_ONLY_PATHS allowlist; only ever asked about demotes. A requested row is exempt."""
        if row.get("id") in self.req_active:
            return not self._req_refusal(row)
        if row.get("id") in self.replacing:
            return False
        if self.only_blocked:  # the allowlist file could not be read this pass: no demotes
            return False
        only = self.cfg.only_paths
        if not only:
            return not self.cfg.only_spec  # an @file that never gave a path is not "every file"
        if self._listed(row):
            return True
        try:
            return bool(self.classgate and self.classgate.ok(row))  # the list stays the outer limit: a broken one returned above
        except Exception:  # a malformed state file must not stop the files on the list
            log.exception("offload by format: closed until the next pass")
            self.classgate.allowed = {"classes": set(), "audio_class": {}}
            return False

    def _listed(self, row) -> bool:
        p = _norm_only(str(row.get("lib_path") or ""))
        # a row that moved (a substitute with another extension, an arr rename) keeps the
        # entry of the path it came from; the entry must still be on the list
        return p in self.cfg.only_paths or self.only_follow.get(p) in self.cfg.only_paths

    def _needs_twins(self, row) -> bool:
        """May the row go only with two identical uploads besides its own: neither listed nor requested, and of a class
        that is open for those alone (classgate by_twins)?"""
        if _test_par2(row["id"], TEST_TWINS_FILE):  # a setup's row: on the list, and through all of this all the same
            return True
        return bool(self.classgate and self.cfg.only_paths and row["id"] not in self.req_active
                    and not self._listed(row) and self.classgate.by_twins(row))

    def refresh_only_paths(self):
        """Start of each pass: an `@file` allowlist is read again. A file that cannot be read,
        or that holds no paths, blocks every demote this pass (never opens them up). The log
        holds the count only, never a path."""
        from . import slowpull
        self.replacing = slowpull.open_rows(self.db())
        if self.cfg.only_unset:  # fail closed: a lost .env line must not mean "all files"
            self.only_blocked = True
            if not getattr(self, "_only_unset_logged", False):  # once per process, not every pass
                self._only_unset_logged = True
                log.error("TIERING_ONLY_PATHS is empty or unset; demotes are refused "
                          "(set paths, @file, or `all`)")
            return
        if not self.cfg.only_spec:
            self.only_blocked = False
        if not self.cfg.only_spec and not self.cfg.only_paths:
            return
        try:
            f = getattr(self.state, "only_follow", None)
            self.only_follow = dict(f(self.db())) if f else {}
        except Exception as e:  # noqa: BLE001  # no pairs: only the listed paths count
            self.only_follow = {}
            log.warning("TIERING_ONLY_PATHS: moved paths not readable (%s)", type(e).__name__)
        if not self.cfg.only_spec:
            return
        try:
            new = parse_only_paths(self.cfg.only_spec)
        except ValueError as e:
            self.only_blocked = True
            log.warning("TIERING_ONLY_PATHS: %s; demotes are stopped this pass", e)
            return
        if new != self.cfg.only_paths:
            log.info("TIERING_ONLY_PATHS: now %d path(s) (was %d)", len(new),
                     len(self.cfg.only_paths))
        self.cfg.only_paths = new
        self.only_blocked = False  # set last: a blocked list never reads as open in between

    def announce_only_paths(self):
        """Once at start: the allowlist's size, and how many of its paths match no row."""
        only = self.cfg.only_paths
        if not only:
            return
        log.info("TIERING_ONLY_PATHS: only %d path(s) may be offloaded", len(only))
        try:
            known = {_norm_only(str(r.get("lib_path") or ""))
                     for r in self.state.list_files(self.db())}
        except Exception as e:
            log.warning("TIERING_ONLY_PATHS: rows not readable (%s)", type(e).__name__)
            return
        missing = len(only - known)
        if missing:
            log.warning("TIERING_ONLY_PATHS: %d path(s) match no row", missing)

    def relink_moved_mount(self) -> dict:
        """Once at start, APPLY only: offloaded files whose L still points at the old mount
        directory (before TIERFS_MOUNT moved to the fs/ subfolder) are pointed at the
        mount. Returns the count per outcome; a skip leaves the file as it was."""
        out: dict = {}
        relink = self.deps.relink
        if not self.cfg.apply or not self.cfg.tierfs_mount or relink is None:
            return out
        try:
            rows = self.state.list_files(self.db(), "offloaded")
        except Exception as e:
            log.warning("relink at start: rows not readable (%s)", type(e).__name__)
            return out
        wait = 60.0  # tierfs is up before the runner starts; the first entry may still be loading
        for row in rows:
            try:
                r = relink(self.db(), row, wait)
            except Exception as e:  # never stops the start
                r = f"skip: {type(e).__name__}"
            wait = 2.0
            key = str(r).split(":", 1)[0]
            out[key] = out.get(key, 0) + 1
            if key == "skip":
                log.warning("%s: relink %s", row["id"], r)
            elif key == "relinked":
                log.info("%s: L now points at the mount", row["id"])
        if out.get("relinked") or out.get("skip"):
            log.info("relink at start: %s", out)
        return out

    def _open(self):
        """A connection of the caller's own (sqlite keeps one per thread). Only the first, at
        start-up, may create the database: once the runner runs, a missing file means the state
        folder was moved aside (the restore README's step 2), and a new empty database there would
        split the state in two. Then the open fails and the caller skips its work."""
        if self._db is not None:
            existing = getattr(self.state, "open_existing_db", None)
            if existing is not None:
                return existing(self.cfg.db)
        return self.state.open_db(self.cfg.db)

    def db(self):
        if self._db is None:
            self._db = self._open()
        return self._db

    def _night_file(self):
        # a test job's one-shot pass has its own window: it must not overwrite the main runner's record
        return os.environ.get("TIERING_NIGHT_FILE") or self.cfg.db + ".night.json"

    def _load_night(self):
        try:
            with open(self._night_file()) as fh:
                d = json.load(fh)
            night = {"start": float(d["start"]), "bytes": int(d["bytes"]),
                     "failed": bool(d["failed"]), "why": str(d.get("why") or "")}
            # AltMount's failed imports of the night, settled when the night is over
            if isinstance(d.get("suspect"), list):
                night["suspect"] = [str(x) for x in d["suspect"]]
            if isinstance(d.get("doubts"), dict):
                night["doubts"] = {str(k): str(v) for k, v in d["doubts"].items() if v}
            # a restart inside the window must not qualify tonight's rows again, nor forget a hold
            if isinstance(d.get("tried"), list):
                night["tried"] = [str(x) for x in d["tried"]]
            if isinstance(d.get("short"), dict):
                night["short"] = {str(k): v is True for k, v in d["short"].items()}
            night["ends"] = int(d.get("ends") or 0)
            if isinstance(d.get("worn"), list):
                night["worn"] = [str(x) for x in d["worn"]]
            if isinstance(d.get("prelink"), dict):
                night["prelink"] = {str(k): str(v) for k, v in d["prelink"].items()}
            if isinstance(d.get("exact"), list):
                night["exact"] = [str(x) for x in d["exact"]]
            if isinstance(d.get("indexers_hold"), (int, float)):
                night["indexers_hold"] = float(d["indexers_hold"])
            return night
        except (OSError, ValueError, KeyError, TypeError):
            return {"start": None, "bytes": 0, "failed": False}

    def _save_night(self):
        if not self.cfg.apply:
            return
        tmp = f"{self._night_file()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(self.night, fh)
        os.replace(tmp, self._night_file())

    def _break_busy(self) -> bool:
        """A requested test row is active, or a player waited on an offloaded file lately (tierfs want)."""
        with self.mu:
            return bool(self.req_active) or any(self.clock() - t < WATCHED_TTL for t in self.watched.values())

    def _break_watched(self) -> str:
        """Why no demote may start in the daily break, "" when nobody is watching: any session of any user (paused
        too), or no answer from Plex, counts as watching. Asked at most every BREAK_WATCH_TTL s, never under self.mu;
        said once when the answer changes."""
        with self._watch_mu:
            t, why = self._watch_cache
            if t is not None and 0 <= self.clock() - t < BREAK_WATCH_TTL:
                return why
            out: dict = {}

            def ask():
                try:
                    out["n"] = len(plex_watch.sessions())
                except Exception as e:  # noqa: BLE001
                    out["err"] = type(e).__name__
            th = threading.Thread(target=ask, daemon=True)
            th.start()
            th.join(BREAK_WATCH_WAIT)  # a short wait: a Plex that is slow is a Plex somebody may be using
            why = "plex did not answer" if "n" not in out else "somebody is watching" if out["n"] else ""
            if why != self._watch_said:
                log.info("demotes in the break: %s", "nobody is watching" if not why else f"stopped: {why}")
                self._watch_said = why
            self._watch_cache = (self.clock(), why)
            return why

    def _tonight(self, now, id=None):
        """The night record for now (reset when a new night begins), or None. A requested row's
        is the requests' own, whatever the time."""
        if id is not None and id in self.req_active:
            return self.req_night
        start = night_of(now, self.cfg.window)
        old = None
        with self.mu:
            if self.night["start"] != start:
                old = self.night
                self.night = {"start": start, "bytes": 0, "failed": False}
                self._save_night()
            night = self.night
        if old is not None:
            self._settle_doubts(old)
        return night

    def _suspect(self, n, id, upload):
        """AltMount failed `upload` for the row tonight (`n`), our own checks having passed."""
        with self.mu:
            rows = n.setdefault("suspect", [])
            if id not in rows:
                rows.append(id)
            if upload:
                n.setdefault("doubts", {})[str(id)] = upload
            count = len(rows)
            self._save_night()
        if count >= SUSPECT_ALERT_ROWS:
            self._once("altmount_suspect", f"night {n['start']}", rows=count)

    def _settle_doubts(self, night):
        """A night is over. Each upload AltMount failed to import on it (our own checks having
        passed) gets one doubt (``Deps.doubt``); a doubt on a second night strikes the upload.
        A night with such failures on SUSPECT_ALERT_ROWS rows or more was an AltMount
        incident: no doubt is recorded for any of them."""
        doubts = night.get("doubts") or {}
        if not doubts:
            return
        rows = len(set(night.get("suspect") or ()) | set(doubts))
        if rows >= SUSPECT_ALERT_ROWS:
            log.warning("AltMount failed the imports of %d rows in one night: an AltMount "
                        "incident, no upload is doubted for it", rows)
            return
        if self.deps.doubt is None:
            return
        keys = sorted(set(doubts.values()))
        try:
            struck = int(self.deps.doubt(keys) or 0)
        except Exception as e:  # noqa: BLE001  # a lost doubt only delays a strike
            log.warning("AltMount doubts not recorded: %s", type(e).__name__)
            return
        log.info("AltMount failed %d upload(s) last night: doubted; %d struck on a second night",
                 len(keys), struck)

    def _alert(self, kind, id, **detail):
        raise_alert(self.cfg, self.clock(), kind, id, **needs.with_item(self, kind, id, detail))

    def _note_failure(self, now, why: str = "", id=None, worn=False):
        """Any demote or promote failure stops the night's demotes. why: what failed, kept
        (the first one of the night) so the skip line says what it was. id: the row; a test
        row's failure (`_test_row`) does not stop them. worn: a file offloaded earlier lost a
        piece upstream; only the WORN_STOP_ROWS-th such file of a night stops them."""
        if id is not None and (_test_row(id) or self.test_marked.get(id, {}).get("row")):
            log.warning("the night's demotes go on: %s is a test row (%s)", id, why[:160])
            return
        n = self._tonight(now)
        if n is not None:
            with self.mu:
                if worn:
                    n["worn"] = sorted({*n.get("worn", ()), str(id)})
                    if len(n["worn"]) < WORN_STOP_ROWS:
                        self._save_night()
                        log.warning("the night's demotes go on: %s (%d of %d files)", why[:160], len(n["worn"]), WORN_STOP_ROWS)
                        return
                n["failed"] = True
                if why and not n.get("why"):
                    n["why"] = why[:160]
                self._save_night()

    def _kv_get(self, db, key, default=None):
        f = getattr(self.state, "kv_get", None)
        try:
            return f(db, key, default) if f else default
        except Exception as e:
            log.error("kv read %s failed: %s", key, type(e).__name__)
            return default

    def _kv_set(self, db, key, value):
        f = getattr(self.state, "kv_set", None)
        if f is None or not self.cfg.apply:
            return
        try:
            f(db, key, value)
        except Exception as e:
            log.error("kv write %s failed: %s", key, type(e).__name__)

    def _kv_set_confirmed(self, db, key, value) -> bool:
        """Write and read back: True only when the stored value is what was written. Errors are
        never swallowed into a success (a full pool, a lock held too long): the caller decides."""
        f, g = getattr(self.state, "kv_set", None), getattr(self.state, "kv_get", None)
        if f is None or g is None or not self.cfg.apply:
            return False
        try:
            f(db, key, value)
            back = g(db, key, None)
            return back == json.loads(json.dumps(value))
        except Exception as e:  # noqa: BLE001
            log.error("kv write %s failed: %s", key, type(e).__name__)
            return False

    def _load_persisted(self, db):
        """State that must survive a restart: the slot_timeout de-dup, the events cursor
        and the weekly flags still waiting for a promote."""
        if self._loaded:
            return
        self._loaded = True
        self.slot_alerted = {(float(n), str(i)) for n, i in self._kv_get(db, "slot_alerted", [])}
        self.ops_seq = int(self._kv_get(db, "ops_seq", 0) or 0)
        self.flag_seq = int(self._kv_get(db, "weekly_flag_cursor", 0) or 0)
        self.weekly_last = float(self._kv_get(db, "weekly_last_ts", 0) or 0)
        saved = self._kv_get(db, "want_last", {}) or {}
        with self.mu:
            self.want_last = {**{str(k): float(v) for k, v in saved.items()}, **self.want_last}
        self.flagged = set(self._kv_get(db, "flagged", []))
        try:
            ls = getattr(self.state, "kv_list", None)
            parked = ls(db, PAGE_WAIT_KEY) if ls else {}
        except Exception as e:  # noqa: BLE001  # still in kv: the next start reads them
            log.error("kv read %s failed: %s", PAGE_WAIT_KEY, type(e).__name__)
            parked = {}
        with self.mu:  # a parked page-open swap goes on after a restart, at its stored turn
            for id, w in parked.items():
                if id not in self.night_swaps:  # a page open came before this first pass: its swap is newer
                    self.page_wait[id] = {**w, "busy": False}
                    self.night_swaps.add(id)
        self.silent_last = set(self._kv_get(db, "silent_last", []) or [])
        self.restore_miss = {str(k): float(v) for k, v in (self._kv_get(db, "restore_miss", {}) or {}).items()}
        self.par2_miss = {str(k): list(v) for k, v in (self._kv_get(db, "par2_miss", {}) or {}).items()}
        self.damaged = {str(k): list(v) for k, v in (self._kv_get(db, "local_damaged", {}) or {}).items()}
        self.nzb_miss = {str(k): float(v) for k, v in (self._kv_get(db, "nzb_miss", {}) or {}).items()}
        self.nzb_ahead = {str(k): list(v) for k, v in (self._kv_get(db, "nzb_ahead", {}) or {}).items()}
        # A movie's miss from before the release names existed (NAMES_FROM) was recorded without one: it does not count
        # once (its kept "refused" verdict neither). Written back, so a restart finds nothing to drop. shortcut: delete
        # this block and NAMES_FROM a week after the deploy, when every such miss has run out anyway.
        old = [k for k, t in self.nzb_miss.items() if t < NAMES_FROM and (r := self.state.get(db, k)) and r.get("kind") == "movie"]
        if old:
            for k in old:
                self.nzb_miss.pop(k)
                self.nzb_ahead.pop(k, None)
            self._kv_set_copy(db, "nzb_miss", self.nzb_miss)
            self._kv_set_copy(db, "nzb_ahead", self.nzb_ahead)

    def _promote_disks(self, planned=()) -> set:
        """The demote keys a promote (planned, queued or running) holds: the disk it writes to. "?" = every disk: that
        disk is unknown, the promote is urgent (a viewer keeps all of Usenet), or a qualify may read whole uploads back."""
        with self.mu:
            running, queued = set(self.promote_running), [*planned, *self.promote_todo]
        # an unwatched promote that was refused for room or waits for the slot holds nothing (it would lock out the demotes
        # that free the disk); a queued one holds only while a worker is free to take it
        free = max(0, self.cfg.promote_concurrency - len(running))
        ids = set(running)
        for i in queued:
            if i in ids:
                continue
            if self._urgent(i) or i in self.ahead_holding:
                ids.add(i)
            elif i not in self.ahead_idle and free > 0:
                ids.add(i)
                free -= 1
        ids = {i for i in ids if self._urgent(i) or i in self.ahead_holding or i not in self.ahead_idle}
        # a test row's promote (its test plays and watches it) never holds the night's demotes
        return {"?" if self.cfg.qualify_full_read or self._urgent(i) else self.promote_key.get(i, "?")
                for i in ids if not (self.test_marked.get(i, {}).get("row") or _test_row(i))}

    @staticmethod
    def _disk_held(held, key) -> bool:
        return bool(held) and (key == "?" or not held.isdisjoint(("?", key)))

    def _search_held(self, id, now) -> bool:
        """The search sites could not answer a moment ago and this row would ask them. One whose NZB the look-ahead
        found within SEARCH_KEEP_S does not (its answers and NZB are saved), a requested row waits for its own only."""
        v = self.nzb_ahead.get(str(id))
        return now < self.night.get("indexers_hold", 0.0) and id not in self.req_active \
            and not (v and len(v) == 3 and now - v[2] < newznab.SEARCH_KEEP_S)

    def _demote_block(self, now, own=None, others: bool = True, req: bool = False, key="") -> str:
        """Why demotes may not run right now, or "" when they may. key: the disk the demote reads
        from ("?" = unknown); without it only a promote that holds every disk counts. own: a running demote's id, whose
        reservation is not counted against itself. others False: no reservation is counted
        (a row past its qualify was counted at admission). req: for a requested row: the requests' own
        night, at any hour, with no weekly check and no register of the night."""
        if not req and night_start(now, self.cfg.window) is None and (
                not self.serving or self._break_busy() or self._break_watched()):
            return "outside the demote window"  # in the break only in the serving process, while nobody watches Plex
        if not self.complete:
            return "a Plex read failed this pass"
        n = self.req_night if req else self._tonight(now)
        if n["failed"]:
            return "a demote or promote failed tonight" + (f" ({n['why']})" if n.get("why") else "")
        if req and now < n.get("indexers_hold", 0.0):  # the requests' own; the night's holds single rows (_search_held)
            return "the indexers could not answer a qualify"
        if not self.history_ok:
            return "the Plex play history looks wiped or truncated"
        if self._disk_held(self._promote_disks(), key):
            return "a promote is pending"
        if n["bytes"] + (self._reserved(own) if others else 0) >= self.cfg.demote_bytes_per_night:
            return "the night's byte cap is reached"
        if req:
            return ""
        if own is None and (mover := ops.mover_running()):  # Penn 12-30: the movers' hours come first; the file in hand finishes
            return f"a mover is running ({mover})"
        if self._weekly_due(now) and not self._weekly_parked(now):
            if not self.weekly_running or self.weekly_trouble is None:
                return "the weekly check has not finished"
            if self.weekly_trouble:
                return f"the running check found trouble ({self.weekly_trouble})"
        if self.deps.register is not None and \
                not (self.register_state["start"] in (night_of(now, self.cfg.window), next_night_start(now, self.cfg.window))
                     and self.register_state["ok"]):  # in the break from the lead on, last night's or tonight's
            return "tonight's register did not succeed"
        return ""

    # ---- requests from test setups

    def _req_set(self, name, id, state, why=""):
        """Record a requested row's state and rewrite the request's result file (tmp + replace)."""
        with self.mu:
            cur = self.req_rows.setdefault(name, {})
            cur[id] = {"state": state, "why": why, "ts": self.clock()}
            if state in REQ_FINAL:
                if self.req_active.get(id) == name:  # a newer request may own the row by now
                    del self.req_active[id]
                    torrent.OFFLOAD_IDS.discard(id)
                if not self.req_active:  # nothing asked for any more: the next request counts from zero
                    self.req_night = {"start": 0.0, "bytes": 0, "failed": False, "tried": []}
            else:
                self.req_active[id] = name
            path = os.path.join(_req_dir(), name + ".result.json")
            try:
                with open(path + ".tmp", "w") as fh:
                    json.dump({"rows": cur}, fh)
                os.replace(path + ".tmp", path)
            except OSError as e:
                log.error("request result %s not written: %s", name, type(e).__name__)

    def _req_refusal(self, row) -> str:
        """Why a requested row is not taken (the setup made its hold copy and test-hold entry before asking)."""
        if row is None or row["state"] not in ("whole", "offloading"):
            return "no such row, or not whole"
        if not _test_hold(row["id"]):
            return "not a test-hold row"
        if _hold_copy_size(row["id"]) != int(row.get("size") or -2):
            return "no hold copy of the row's size"
        return ""

    def _requests(self, db, now, rows):
        """The queued and running requested rows, in request order. Takes new request files in,
        expires what was not taken in time or whose file is gone, runs register when it is stale."""
        d = _req_dir()
        try:
            names = sorted(f[:-5] for f in os.listdir(d) if f.endswith(".json") and not f.endswith(".result.json"))
        except OSError:
            names = []
        by_id = {r["id"]: r for r in rows}
        order, queued = [], False
        for name in names:
            try:
                with open(os.path.join(d, name + ".json")) as fh:
                    req = json.load(fh)
                ids, until = [str(i) for i in req["rows"]], float(req["until"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if name not in self.req_rows:  # new, or the service was restarted: what has ended stays ended
                old = _req_result(d, name)
                self.req_rows[name] = {i: v for i, v in old.items() if isinstance(v, dict) and v.get("state") in REQ_FINAL}
            cur = self.req_rows[name]
            for id in ids:
                if id not in cur:
                    why = self._req_refusal(by_id.get(id))
                    if not why:
                        with self.mu:  # asked again (a new request): not tried by an earlier one
                            if id in self.req_night["tried"]:
                                self.req_night["tried"].remove(id)
                    self._req_set(name, id, "refused" if why else "queued", why)
                    if not why:
                        with self.mu:  # the newest request decides; one that ended meanwhile leaves nothing behind
                            on = req.get("torrent") and self.req_active.get(id) == name
                            (torrent.OFFLOAD_IDS.add if on else torrent.OFFLOAD_IDS.discard)(id)
                if id not in by_id and cur[id]["state"] == "queued":
                    self._req_set(name, id, "refused", "the row is gone")
                if now > until and cur[id]["state"] == "queued":
                    self._req_set(name, id, "expired", "not taken before its time ran out")
                if self.req_active.get(id) == name and id in by_id and id not in order:
                    order.append(id)
                    queued = queued or cur[id]["state"] == "queued"
        for name in list(self.req_rows):
            if name in names:
                continue
            for id, v in list(self.req_rows[name].items()):
                if v["state"] == "queued":
                    self._req_set(name, id, "expired", "request withdrawn")
            if not any(v["state"] not in REQ_FINAL for v in self.req_rows[name].values()):
                del self.req_rows[name]
                try:
                    os.remove(os.path.join(d, name + ".result.json"))
                except OSError:
                    pass
        if queued and not self._req_register(db, now):
            order = [i for i in order if self.req_rows[self.req_active[i]][i]["state"] != "queued"]  # a running one stays planned
        return [by_id[i] for i in order]

    def _req_register(self, db, now) -> bool:
        """The night's register guards demotes; a request outside the night runs it itself when the
        last good one is old, never beside a running demote. False: not yet."""
        reg = self.deps.register
        if reg is None or now - self.register_ok_ts <= REQ_REG_MAX_AGE:
            return True
        with self.demote_cv:
            if self.demote_busy or now < self.req_reg_retry:
                return False
            self.req_registering = True  # no worker takes a row until it ends
        try:
            bad = self._register_verdict(reg(db, self.cfg.apply))
        except Exception as e:
            bad = f"{type(e).__name__}: {e}"
        finally:
            self.req_registering = False
        if bad:
            self.req_reg_retry = now + REGISTER_RETRY
            log.error("register for a request unhealthy (%s); trying again in %d min", bad, REGISTER_RETRY // 60)
            return False
        self.register_ok_ts = now
        return True

    # ---- weekly check

    def _weekly_due(self, now) -> bool:
        if self.deps.weekly is None or not self.cfg.apply:
            return False
        every = self.cfg.check_every_h * 3600.0
        # a little slack: a run that starts a few minutes later each night must not skip one
        slack = min(3600.0, every * 0.1)
        return self.weekly_running or now - self.weekly_last >= every - slack

    def _weekly_parked(self, now) -> bool:
        """A due check that waits for the night (it was tried in this process and runs daily): it holds nothing
        until the window opens, so the demotes of the break are not held for it."""
        return not self.weekly_running and self.weekly_tried and self.cfg.check_every_h >= 24 \
            and night_start(now, self.cfg.window) is None

    def _weekly(self, db, now):
        """Start the nightly check when the last start is a day old: on start-up, and at
        the start of the demote window. It runs on its own thread; demotes wait."""
        if not self._weekly_due(now) or self.weekly_running or now < self.weekly_retry_at:
            return
        if self._weekly_parked(now):
            return  # a daily check waits for the night; a more frequent one starts when due
        self.weekly_tried = True
        self.weekly_running = True
        # "" = nothing found yet, demotes may run alongside; None = this check cannot report trouble
        self.weekly_trouble = "" if _accepts(self.deps.weekly, "on_trouble") else None
        try:
            self._spawn(self._weekly_worker)
        except Exception:  # no thread: the flag would hold every later check, and with it the demotes
            self.weekly_running = False
            raise

    def _check_trouble(self, why):
        if not self.weekly_trouble:
            self.weekly_trouble = why
            log.warning("the running check found trouble (%s): demotes wait until it is done", why)

    def _weekly_worker(self):
        try:
            db = self._open()
            started = self.clock()
            log.info("nightly check start")
            fn = self.deps.weekly
            summary: dict = {}
            kw: dict = {}
            if _accepts(fn, "budget_s"):
                kw["budget_s"] = min(self.cfg.check_max_h * 3600.0, until_movers(started))
            if _accepts(fn, "summary"):
                kw["summary"] = summary
            if _accepts(fn, "lost_hook"):
                kw["lost_hook"] = lambda lost, info: self._on_lost(db, lost, info)
            if _accepts(fn, "on_trouble"):
                kw["on_trouble"] = self._check_trouble
            if _accepts(fn, "stop"):
                kw["stop"] = self.stop.is_set
            with self.check_mu, nntp_stat.later():  # serves later: a demote's STATs come first
                end = started + min(self.cfg.check_max_h * 3600.0, until_movers(started))
                try:
                    self._first_minutes(db, end)
                except Exception as e:  # noqa: BLE001  # the night's check runs without it
                    log.warning("the check of the first minutes failed: %s: %s", type(e).__name__, e)
                if "budget_s" in kw:  # one budget for both
                    kw["budget_s"] = max(0.0, end - self.clock())
                fn(db, **kw)
            for id, upload in (summary.get("suspect") or {}).items():
                self._suspect(self._tonight(self.clock()), id, upload)
            if self.stop.is_set() and summary.get("finished") is False:
                # a stop is not a night's check: it re-runs at the next start (rows checked go last)
                log.info("nightly check ended by the runner stop; %d rows unchecked, it re-runs at start",
                         len(summary.get("unreached") or []))
                return
            # the start time, not the end: a long run must not push every night later
            self.weekly_last = started
            self._kv_set(db, "weekly_last_ts", started)
            self._kv_set(db, "weekly_cursor", {"ts": started, "finished": summary.get("finished", True),
                                               "unreached": len(summary.get("unreached") or [])})
            if summary.get("finished") is False:
                log.warning("nightly check stopped at its time budget; %d rows go first tomorrow",
                            len(summary.get("unreached") or []))
            if "silent" in summary:
                self._silent_providers(db, summary["silent"])
            log.info("nightly check done; whole-file remote reads in the last %d h: %s",
                     int(bgreads.WINDOW_S // 3600), self.reads.used())
            # own thread: an import that hangs must not keep weekly_running up (demotes wait on it)
            self._spawn(lambda: self._prove_backups(self._open()))
        except Exception as e:
            self._alert("weekly_failed", "-", reason=f"{type(e).__name__}: {e}")
            self.weekly_retry_at = self.clock() + WEEKLY_RETRY  # demotes stay blocked meanwhile
        finally:
            self.weekly_running = False

    def _silent_providers(self, db, silent):
        """A refused login or a used-up quota needs a person at once; no answer only on a second night."""
        for n, kind in silent.items():
            if kind in ("auth", "quota") or n in self.silent_last:
                self._alert("provider_silent", "-", provider=n, reason=kind)
        self.silent_last = set(silent)
        self._kv_set(db, "silent_last", sorted(silent))  # a restart between two nights must not lose the first
        if not silent:
            needs.solved(self, "provider")

    # ---- the check on a play-screen open

    def _page_feed_forever(self):
        """Queue each play-screen open Plex reports; the newest replaces an older one of the same title."""
        wait = 30.0
        while not self.stop.is_set():
            kw = {"on_play": self._play_pressed} if _accepts(self.deps.page_opens, "on_play") else {}
            try:
                for rk in self.deps.page_opens(self.stop, **kw):
                    wait = 30.0
                    self.page_top = rk
                    if self.deps.page_start is not None:
                        self._spawn(lambda rk=rk: self._page_start(rk))
                    with self.mu:
                        self.page_q.pop(rk, None)
                        self.page_q[rk] = self.clock()
                    self.page_wake.set()
            except Exception as e:  # noqa: BLE001  # the feed comes back; the nightly check still runs
                log.warning("play-screen feed: %s; again in %.0f s", type(e).__name__, wait)
                wait = min(wait * 2, 600.0)
            self.stop.wait(wait)

    def _play_pressed(self, rk):
        """Plex says somebody plays `rk`: an offloaded file of it is fetched from here on, not once its local start is
        nearly read or the next pass sees the session. Told every few seconds: looked at once a minute."""
        now = self.clock()
        if now - self.play_told.get(rk, -1e9) < 60:
            return
        self.play_told = {k: t for k, t in self.play_told.items() if now - t < 60} | {rk: now}
        try:
            for r in self.state.list_files(self._open(), "offloaded"):
                if str(r.get("rating_key")) == str(rk) and ops.is_small(self.cfg.manifests, r["id"]):
                    self._want({"id": r["id"], "ts": now})
        except Exception as e:  # noqa: BLE001  # tierfs and the next pass ask too
            log.warning("a pressed play was not passed on: %s", type(e).__name__)

    def _warm_alt(self, row):
        """Prepare the first good backup of a fully remote file (import, articles, first bytes) beside its own download, so
        a rebuild does not start that work with a viewer waiting. The stored list only: no search, no other NZB download.
        At a page open and at the start of a viewer's promote; dropped when the play ends or after WARM_TTL_S."""
        id = row["id"]
        if not ops.is_small(self.cfg.manifests, id):
            return  # only a fully remote file has nothing on disk to read a gap from
        if not self.cfg.apply or self.deps.page_start is None or row.get("state") not in ("offloaded", "promoting") or (_test_donor(id) and not _test_par2(id, os.environ.get("TIERING_TEST_WARM_FILE") or TEST_WARM_FILE)) or id in self.warming or os.environ.get("TIERING_LIVE_STITCH") == "0":
            return
        self.warming.add(id)

        def run():
            try:
                from . import state as st
                from . import substitute as sub
                from . import wiring
                db = st.open_existing_db(self.cfg.db)
                try:
                    d = wiring.substitute_deps(self.cfg, live=True)
                    if (sub._one(db, sub.WARM_KEY, id) or {}).get("stand"):
                        with nntp_stat.later():  # beside everything else: the look at the start of the standing one
                            sub.stand_check(db, row, d)
                    else:
                        sub.warm(db, row, d)
                finally:
                    db.close()
            except Exception as e:  # noqa: BLE001  # only a head start
                log.warning("the alternative of %s was not prepared: %s", id[:8], type(e).__name__)
            finally:
                self.warming.discard(id)
        self._spawn(run)

    def _warm_sweep(self, db):
        """Prepared alternatives nobody took (the page was opened, nothing played) go after WARM_TTL_S."""
        if self.deps.page_start is None:
            return
        try:
            from . import substitute as sub
            old = [k for k, v in sub._all(db, sub.WARM_KEY).items() if self.clock() - float(v.get("ts") or 0) >= sub.WARM_TTL_S]
            if old:
                from . import wiring
                d = wiring.substitute_deps(self.cfg, live=True)
                for k in old:
                    sub.drop_warm(db, k, d, older_than=sub.WARM_TTL_S)  # a standing one is left to the nightly stand_check
        except Exception as e:  # noqa: BLE001  # the next pass tries again
            log.warning("prepared alternatives were not swept: %s", type(e).__name__)

    def _page_start(self, rk):
        """An opened page: the first minutes of its fully remote file are fetched at once, beside the check of its
        articles. The page opened last wins, and a viewer's fetch or the file's own ends it. A piece that is there but
        wrong on every copy gets the head start with the live rebuild, unless the check hands the file on."""
        try:
            for r in self.state.list_files(self._open(), "offloaded"):
                id, ms = r["id"], self.durations.get(r["id"]) or r.get("play_ms")
                if str(r.get("rating_key")) != str(rk) or not ms:
                    continue

                def stop(id=id):
                    return self.page_top != rk or self.stop.is_set() or id in self.promote_running \
                        or self._watched_running(but=id)
                t0 = self.clock()
                if not stop():
                    self._warm_alt(r)
                bad = None if stop() else self.deps.page_start(r, ms, stop)
                log.info("play-screen open: the first minutes of %s: %s (%.0f s)", id, "stopped" if stop() else
                         "a piece is wrong on every copy" if bad is not None else "here", self.clock() - t0)
                if bad is None or stop():
                    continue
                while self.page_now == rk or rk in self.page_q:  # the check: a healthy copy goes before a rebuild
                    if self.stop.wait(1) or self.clock() - t0 > PAGE_OPEN_TTL:
                        break
                if id not in self.night_swaps:
                    self._head_start(id)
        except Exception as e:  # noqa: BLE001  # only a head start: a play works without it
            log.warning("the first minutes of an opened page: %s: %s", type(e).__name__, e)

    def _page_check_forever(self):
        db = None
        while not self.stop.is_set():
            self.page_wake.wait(60)
            self.page_wake.clear()
            try:
                if db is None:  # opened here: a database that is busy at the start must not end the thread
                    db = self._open()
                if self.deps.page_start is not None:
                    self.deps.page_start(None, None, None)  # what was kept long enough goes
                self._page_swap_retry(db)
            except Exception as e:  # noqa: BLE001
                log.error("play-screen swap retry failed: %s: %s", type(e).__name__, e)
            while db is not None and not self.stop.is_set():
                with self.mu:
                    if not self.page_q:
                        break
                    rk, ts = self.page_q.popitem(last=True)  # the newest open first
                    self.page_now = rk
                if self.clock() - ts <= PAGE_OPEN_TTL:
                    try:
                        self._page_check(db, rk)
                    except Exception as e:  # noqa: BLE001
                        log.error("play-screen check failed: %s: %s", type(e).__name__, e)
                self.page_now = None

    def _page_check(self, db, rk) -> bool:
        """A play-screen open checks its offloaded rows now (a STAT of every article, as the nightly
        check does), so a lost part is repaired before a play. It never waits for the scheduled check:
        it runs beside it on this thread's own connection. A confirmed loss is handed over as soon as
        the file's own articles are known, before its backups are STATed (`weekly.run_weekly`).
        run_weekly(only=) writes no report and no attempts file and the cursor is the worker's, so
        the two runs share only rows (guarded writes of the same fields) and the backup list."""
        now = self.clock()
        mine = [r for s in ("offloaded", "promoting") for r in self.state.list_files(db, s)
                if str(r.get("rating_key")) == str(rk)]
        # a loss a check already confirmed (and handed on) waits for no new STAT, and is not handed on again
        known = {r["id"] for r in mine if self._page_known(db, r) and self._head_start(r["id"])}
        if known:
            log.info("play-screen open: %d row(s) with a known loss, the rebuild is prepared now", len(known))
        ids = {r["id"] for r in mine if (r["state"] == "offloaded" or self._flag_only(r["id"])) and r["id"] not in known
               and (now - float(r.get("last_check_ts") or 0) > PAGE_CHECK_FRESH or ops._articles_gone(db, r["id"], r))}
        if not ids:
            return False
        log.info("play-screen open: checking %d offloaded row(s) now", len(ids))
        self.deps.weekly(db, only=ids,
                         lost_hook=lambda lost, info: self._on_lost(db, lost, info, page=True))
        return True

    def _flag_only(self, id) -> bool:
        """This promote runs only because of a flag, for a fully remote file: nobody waits for it, and a swap costs a
        small part of what it fetches."""
        return (id in self.promote_running and id in self.flagged and id not in self.want_off and not self._urgent(id)
                and ops.is_small(self.cfg.manifests, id))

    def _page_known(self, db, r) -> bool:
        """A check confirmed pieces of this row gone and nothing found them again since; no swap runs or
        waits for it, and no backup could take over (that swap stays the STAT's to start, as before)."""
        return (ops._articles_gone(db, r["id"], r) and r["id"] not in self.night_swaps
                and not ((r["state"] == "offloaded" or self._flag_only(r["id"])) and self._replace_on() and self._page_backup(db, r)))

    def _head_start(self, id) -> bool:
        """A play-screen open starts a lost file's restore with the live rebuild now, as if the player already
        waited. True when it runs. Only a few at once, never a row a test owns (the test measures its own
        start), and never while anybody plays anything, a test's play too: the GPU and the line are theirs.
        A viewer who comes later is given way to (`_urgent`)."""
        if (len(self.page_fix) >= PAGE_FIX_MAX or self.live_rks or self._watched_running(but=id)
                or _test_row(id) or self.test_marked.get(id, {}).get("row")):
            return False
        self.page_fix.add(id)  # without it a gone chunk fails the row: nobody watches it yet
        try:
            self._want({"id": id, "ts": self.clock(), "page": True})
        except Exception as e:  # noqa: BLE001  # no thread: the caller's flow still has the row
            log.warning("head start of %s failed: %s", id, type(e).__name__)
        if id not in self.promote_running:  # no promote started: none will take it out again
            self.page_fix.discard(id)
        return id in self.page_fix

    # ---- lost files and the automatic re-download

    def _l_is_symlink_ours(self, row) -> bool:
        """Strict, for a delete: exactly one disk path for lib_path, and it is a symlink whose
        target is this row's tierfs link (by name, as reconcile and the orphan cleanup do) and
        points into the tierfs mount. Anything else, including "cannot tell", is False."""
        lib = row.get("lib_path")
        if not lib:
            return False
        found = self._find_disk(row)
        if len(found) != 1:
            return False
        ext = os.path.splitext(lib)[1]
        try:
            got = os.readlink(found[0])
        except OSError:
            return False
        mount = self.cfg.tierfs_mount
        if not mount:
            log.warning("re-download: TIERFS_MOUNT is not set, so the check that the link points into the "
                        "tierfs mount is skipped; only its name is compared")
        elif os.path.dirname(os.path.normpath(got)) != os.path.normpath(mount):
            return False
        return os.path.basename(got) == f"{row['id']}{ext}"

    def _detach_l(self, row):
        """Remove L (checked: exactly the tierfs symlink for this row) and return a function that
        puts it back, or None when it cannot be done."""
        if not self._l_is_symlink_ours(row):
            return None
        found = self._find_disk(row)
        if len(found) != 1:  # L went since the check: nothing to take away (and no IndexError for the callers)
            return None
        path = found[0]
        try:
            target = os.readlink(path)
            os.unlink(path)
        except OSError as e:
            log.warning("re-download: could not detach L for %s: %s", row.get("id"), e)
            return None

        def restore():
            if not os.path.lexists(path):
                os.symlink(target, path)
        return restore

    def _l_missing(self, row) -> bool:
        """Nothing is at L on any disk, and its folder is there on exactly one (so a link can go back)."""
        return bool(row.get("lib_path")) and not self._find_disk(row) and len(self._disk_candidates(row)) == 1

    def _l_foreign(self, row) -> bool:
        """L is on exactly one disk and is another file: a real file, or a link that is not to this row's
        id (by name, as reconcile tells an "L replaced"). A link by the right name into another mount, or
        L on several disks, is "cannot tell", not another file."""
        found = self._find_disk(row)
        if len(found) != 1:
            return False
        if not os.path.islink(found[0]):
            return os.path.lexists(found[0])
        try:
            got = os.readlink(found[0])
        except OSError:
            return False
        ext = os.path.splitext(row.get("lib_path") or "")[1]
        return os.path.basename(got) != f"{row['id']}{ext}"

    def _disk_candidates(self, row):
        """Where L would be on disk, whether or not it exists: paths whose folder exists."""
        lib = row.get("lib_path") or ""
        if not lib:
            return []
        have_dir = lambda p: os.path.isdir(os.path.dirname(p))  # noqa: E731
        if self.cfg.path_map:
            return paths.disk_paths(lib, self.cfg.path_map, exists=have_dir)
        return [lib] if have_dir(lib) else []

    def _l_link(self, row):
        """(path, target) of L as it is now, for the record written before a detach."""
        found = self._find_disk(row)
        if len(found) != 1:
            return None
        try:
            return (found[0], os.readlink(found[0]))
        except OSError:
            return None

    def _reattach(self, link) -> None:
        path, target = link
        if not os.path.lexists(path):
            os.symlink(target, path)

    def _relink_l(self, row) -> bool:
        """Put the tierfs symlink back at a missing L (a copy that reads right again). Only where the
        mount holds this id's entry, and never over something that is there."""
        mount = self.cfg.tierfs_mount
        cands = self._disk_candidates(row)
        if not mount or len(cands) != 1 or os.path.lexists(cands[0]):
            return False
        ext = os.path.splitext(row.get("lib_path") or "")[1]
        target = os.path.join(mount, f"{row['id']}{ext}")
        try:
            os.symlink(target, cands[0])
        except OSError as e:
            log.error("re-download: could not put L back for %s: %s", row.get("id"), e)
            return False
        return True

    def _has_restore(self, row) -> bool:
        p = row.get("nzb_path2")
        # a lost row is restored from a live restore path whatever TIERING_AUTO_RESTORE says: that flag
        # only decides whether a bad chunk of a working row brings the file back by itself
        return bool(self.cfg.apply and self.deps.restore is not None and p and os.path.exists(p))

    def _restore_start(self, db, row):
        """Swap a lost row to its backup in its own thread: nobody waits for a picture here (a row somebody does
        wait for is the promote's), so the whole file is not fetched. The outcome goes back to the orchestrator; a swap
        only put off (a reader, the day's limit, a stop) is none, and it asks again. "busy" while one runs, a promote
        or demote holds the row, or swaps are off."""
        id = row["id"]
        with self.mu:
            if id in self.restore_running or id in self.promote_running or id in self.demote_running \
                    or not self._replace_on():
                return "busy"
            self.restore_running.add(id)

        def run():
            ok = False
            try:
                relinked = self._l_missing(row) and self._relink_l(row)  # the swap replaces the link, so it has to be there
                asked = self._redl and still_asked(self._redl.pending(self._open()).get(id) or {}, self.clock())
                ok = self._replace_one(id, "lost", PAGE_HEAD_MIN_S if asked else None)  # as for a page open: no day's limit
                if relinked and not ok:
                    self._detach_l(row)
            finally:
                with self.mu:
                    self.restore_running.discard(id)
                try:
                    rd, db = self._redl, self._open()
                    if rd is not None and (ok or not self._replace_due(db, id)):  # due: it was only put off
                        rd.restore_result(db, id, ok, "" if ok else "no backup could be swapped in", now=self.clock())
                    elif rd is not None and (no := self._kv_get(db, f"substitute_defer:{id}") or {}).get("reason") == READS_SPENT:
                        rd.no_room_for_swap(db, id, int(no.get("bytes") or row.get("size") or 0))
                except Exception as e:  # noqa: BLE001
                    log.error("restore result of %s not noted: %s", id, type(e).__name__)
        try:
            self._spawn(run)
        except Exception:  # no thread: the id would read as busy to the lost flow for good
            with self.mu:
                self.restore_running.discard(id)
            raise
        return "started"

    def redownloader(self):
        """The re-download orchestrator, or None when it cannot act (dry run, no arr
        wiring). Built on first use so a missing arr setting never stops the runner."""
        with self._redl_mu:
            return self._redownloader()

    def _redownloader(self):
        if self._redl is not None:
            return self._redl
        if not self.cfg.apply or self.deps.arrs is None:
            return None
        try:
            arrs = self.deps.arrs()
        except Exception as e:  # noqa: BLE001
            log.error("re-download: arr clients not usable: %s", type(e).__name__)
            return None
        from . import redownload, substitute as sub
        ok = self.deps.altmount_ok or (lambda: True)
        self._redl = redownload.Redownload(
            state=self.state, arrs=arrs, l_ok=self._l_is_symlink_ours,
            busy=lambda id: (id in self.promote_running or id in self.demote_running
                             or id in self.restore_running),
            healthy=ok, alert=self._alert, kv_get=self._kv_get, kv_set=self._kv_set,
            enabled=self.cfg.auto_redownload, max_per_night=self.cfg.redownload_max,
            clock=self.clock, detach_l=self._detach_l,
            id_lock=getattr(self.deps, "id_lock", None) if self.cfg.apply else None,
            confirm=self.deps.confirm_exact, confirm_delay_s=self.cfg.confirm_delay_s,
            restore_start=self._restore_start, has_restore=self._has_restore,
            watching=lambda id: self._is_watched(id) or id in self.want_off,
            l_missing=self._l_missing, relink_l=self._relink_l, reattach=self._reattach,
            l_link=self._l_link, l_foreign=self._l_foreign,
            room=lambda db, n, take: sub.copy_room(db, n, sub.day_bytes(os.environ), self.clock(), take),
            unroom=sub.copy_unbook)
        return self._redl

    def _on_lost(self, db, lost, info, page=False):
        """Called by a check, once, with the rows it confirmed lost (`page`: a play-screen open's)."""
        if not page:  # a mass loss waits for a person: the nightly check does not restore its share of it
            lost = [lr for lr in lost if lr["id"] not in self.first_mass]
        self._hand_lost(db, self._night_swaps(db, self._undo_lost(db, lost), info, page), info, page)

    def _undo_lost(self, db, lost):
        """A swap's new upload that vanished while its original is still held: the original goes back, no backup
        swap and no re-download for it. Returns the rows left for those."""
        if not self.cfg.apply:
            return lost
        from . import substitute as sub, wiring
        rest = []
        for lr in lost:
            u = sub._one(db, sub.UNDO_KEY, lr["id"])
            if not (u and u.get("local") and u.get("held") and os.path.lexists(u["held"])):
                rest.append(lr)
                continue
            try:
                res = sub.undo_substitute(db, lr["id"], wiring.substitute_deps(self.cfg))
            except Exception as e:  # noqa: BLE001  # the row goes the old way
                log.error("%s: the swap was not undone (%s)", lr["id"], type(e).__name__)
                res = None
            self._once("swap_upload_lost", lr["id"], undone=bool(res and res.ok))
            if not (res and res.ok):
                rest.append(lr)
        return rest

    def _hand_lost(self, db, lost, info, page=False):
        """`page`: somebody just opened the play screen of a lost file no backup took over. Its restore
        with the live rebuild starts now, as if the player already waited: a head start on the play button."""
        if page and not info.get("provider_trouble") and len(lost) <= self.cfg.redownload_max:
            for lr in lost:  # first: the re-download flow leaves a watched row alone
                self._head_start(lr["id"])
        rd = self.redownloader()
        if rd is None:
            for lr in lost:
                self._once("lost_file", str(lr["id"]), reason="no automatic re-download")
            return
        try:
            rd.process(db, lost, info, now=self.clock())
            for lr in lost if page else ():
                rd.asked(db, lr["id"])
        except Exception as e:  # noqa: BLE001
            log.error("re-download pass failed: %s: %s", type(e).__name__, e)

    def _first_minutes(self, db, until):
        """Every night: are the articles of the first minutes of each fully remote file still there? A piece that is gone
        there leaves a player no time. The files that lack one get their full check now and are handed on together.
        More than a night's limit of them, with those an earlier check lost and nothing mended yet, is a bad night at a
        provider: one alert, no swap and no restore. Ends at `until`; what a cut-off look found says nothing of the rest."""
        from . import shortstart
        rows, n, skipped, lacking = [], 0, 0, set()
        for r in self.state.list_files(db, "offloaded"):
            ms = self.durations.get(r["id"]) or r.get("play_ms")
            end = min(r["size"], int(r["size"] * pagestart.START_S * 1000 / ms)) if ms else 0
            if r.get("nzb_path") and ops.is_small(self.cfg.manifests, r["id"]) and end > r["head_len"]:
                rows.append((r, end))

        def ids_of(r, end, nzb=None):
            try:
                return shortstart.first_ids(ops._read_restore_nzb(nzb or r["nzb_path"]), r["size"], end)
            except Exception:  # noqa: BLE001  # unreadable: the full check says so
                return []

        def gone(ids):
            per = list(self.deps.stat_ids(ids).values())
            return bool(per) and all(p["status"] == "missing" for p in per)

        def on_twin(r):  # a play reads them there
            return any(ids and any(p["status"] == "ok" for p in self.deps.stat_ids(ids).values())
                       for ids in (ids_of(r, ends[r["id"]], n) for _, n in twin_pairs(r) if n))
        ends = {r["id"]: end for r, end in rows}
        for at in range(0, len(rows), 50):  # asked for together: most nights nothing is missing
            if self.stop.is_set() or self.clock() >= until:
                log.info("first minutes: ended after %d of %d files, nothing is handed on", at, len(rows))
                return
            part = [(r, ids_of(r, end)) for r, end in rows[at:at + 50]]
            skipped += sum(not ids for _, ids in part)
            n += sum(len(ids) for _, ids in part)
            if not gone([i for _, ids in part for i in ids]):
                continue
            for r, ids in part:
                if ids and gone(ids) and not on_twin(r):
                    log.warning("%s: a piece of its first minutes is gone; full check now", r["id"])
                    lacking.add(r["id"])
        log.info("first minutes: %d articles of %d files asked for, %d files left to the monthly check", n, len(rows), skipped)
        open_now = lacking | ({r["id"] for r, _ in rows} & self._unmended(db))
        self.first_mass = lacking if len(open_now) > self.cfg.redownload_max else set()
        if self.first_mass:
            self._alert("first_minutes_mass", "-", lost=len(open_now), limit=self.cfg.redownload_max,
                        reason=f"{len(open_now)} files lack a piece of their first minutes, more than {self.cfg.redownload_max}")
            return
        needs.solved(self, "first_minutes")
        if not lacking or self.stop.is_set() or self.clock() >= until:
            return  # no time left: the next night finds them again
        lost, trouble = [], False

        def found(rows, info):  # told per file
            nonlocal trouble
            lost.extend(rows)
            trouble = trouble or bool(info.get("provider_trouble"))
        kw = {"budget_s": until - self.clock()} if _accepts(self.deps.weekly, "budget_s") else {}
        self.deps.weekly(db, only=lacking, lost_hook=found, **kw)
        if lost:
            self._on_lost(db, lost, {"provider_trouble": trouble, "finished": True})

    def _prove_backups(self, db):
        """A few backups a night get the GPU-free proof (backups.prove_some); a failure only moves
        the entry down. Rows somebody is watching are left alone."""
        if self.deps.prove_backup is None or not self.cfg.apply or self.stop.is_set():
            return
        try:
            now = self.clock()
            rows = [r for r in self.state.list_files(db, "offloaded") if not self._someone_watching(r, now)]
            end = now + until_movers(now)
            self._stand_night(db, rows, end, looks=True)
            self._twin_night(db, rows, end)
            with nntp_stat.later():
                backups.prove_some(db, rows, lambda row, path: self.deps.prove_backup(db, row, path),
                                   stop=lambda: self.stop.is_set() or self.clock() >= end, s=self.state, now=now,
                                   remote=self.cfg.fully_remote)
            self._stand_night(db, rows, end)
            from . import shortstart
            told = self.state.kv_get(db, "no_full_backup") or []
            bare = [r for r in (rows if self.cfg.fully_remote else ()) if r.get("kind") == "movie" and shortstart.no_spare(db, r)]
            new = [r for r in bare if r["id"] not in told]
            if new:  # told once per movie, a night's together; the digest shows the first 200 characters
                path = os.path.join(os.path.dirname(self.cfg.db), "no-full-backup.txt")
                with open(path + ".tmp", "w") as f:
                    f.write("".join(f"{t}\n" for t in sorted(str(r.get("title")) for r in bare)))
                os.replace(path + ".tmp", path)
                self._alert("no_full_backup", "-", rows=len(new), reason=f"{len(new)} more movie(s), {len(bare)} in all, do not "
                            f"go fully remote: no backup is as good as the file. All names: {path}")
                self.state.kv_set(db, "no_full_backup", told + [r["id"] for r in new])
        except Exception as e:  # noqa: BLE001  # a proof never fails the night
            log.warning("backup proofs failed: %s", type(e).__name__)

    def _twin_night(self, db, rows, end):
        """Rows whose twin path is their own get the twin imported again from the archived NZB (substitute.twin_reimport): at
        most TWIN_FIX_NIGHT a night (an import is 10 to 30 s), movies first, none of a row somebody watches, none of a row
        tried in the last 30 days (a failed try goes to the back), and every import is waited for at most TWIN_IMPORT_S and
        stops half an hour before `end` (the movers)."""
        from . import substitute as sub, wiring
        if self.deps.page_start is None or not self.cfg.apply:
            return
        end -= 1800
        now = self.clock()
        todo = sorted((r for r in rows if sub.twin_on_own_path(r) and now - float(self.state.kv_get(db, f"twin_tried:{r['id']}") or 0) >= 30 * 86400),
                      key=lambda r: r.get("kind") != "movie")[:TWIN_FIX_NIGHT]
        if not todo:
            return
        d = wiring.substitute_deps(self.cfg, live=True)
        if hasattr(d.importer, "within"):
            d = dataclasses.replace(d, importer=d.importer.within(TWIN_IMPORT_S, lambda: self.stop.is_set() or self.clock() >= end))
        for r in todo:
            if self.stop.is_set() or self.clock() >= end:
                return
            if self._someone_watching(r, self.clock()):
                continue
            try:
                done = sub.twin_reimport(db, r, d)
            except Exception as e:  # noqa: BLE001  # the next night tries again
                log.warning("twin of %s not imported again: %s", r["id"], type(e).__name__)
                done = ""
            if done:
                log.info("twin of %s: %s", r["id"], done)
            if done.startswith(sub.TWIN_JUDGED):
                self.state.kv_set(db, f"twin_tried:{r['id']}", now)  # judged: not again for 30 days, the rows behind it get their turn
            elif done in sub.TWIN_FAILED:  # a failed try: 7 days aside, so the good rows get their turn; no answer at all is no try
                self.state.kv_set(db, f"twin_tried:{r['id']}", now - 23 * 86400)

    def _stand_night(self, db, rows, end, looks=False):
        """Each movie's standing import (substitute.stand_check) beside the night's proofs: the look at a standing one, and an
        import for a movie with none, at most STAND_NEW_NIGHT new ones (one is an import and the STAT of its NZB, about 40 s:
        an hour) and until `end`. Fully remote movies first, then those that could become remote; one that found none waits
        PROVE_RETRY_S. A row somebody watches now is left alone. The stale ones of rows that are gone go first."""
        from . import substitute as sub, wiring
        if self.deps.page_start is None or not self.cfg.apply:
            return
        d, new, now = wiring.substitute_deps(self.cfg, live=True), 0, self.clock()
        movies = [r for r in rows if r.get("kind") in sub.STAND_KINDS]
        movies.sort(key=lambda r: not ops.is_small(self.cfg.manifests, r["id"]))
        with nntp_stat.later():
            try:
                sub.stand_sweep(db, d)
            except Exception as e:  # noqa: BLE001
                log.warning("standing imports not swept: %s", type(e).__name__)
            for r in movies:
                if self.stop.is_set() or self.clock() >= end:
                    return
                if looks and ops.is_small(self.cfg.manifests, r["id"]):
                    sub.twin_look(db, r, d)  # a twin AltMount lost is no twin: a standing import is made for the movie
                have = (sub._one(db, sub.WARM_KEY, r["id"]) or {}).get("stand")
                tried = float(self.state.kv_get(db, f"stand_tried:{r['id']}") or 0)
                if bool(have) != looks or self._someone_watching(r, self.clock()) or not have and (
                        new >= STAND_NEW_NIGHT or now - tried < backups.PROVE_RETRY_S):
                    continue  # `looks`: only the standing ones, cheap, before the proofs; else the movies with none, after them
                try:
                    done = sub.stand_check(db, r, d)
                except Exception as e:  # noqa: BLE001  # the next night tries again
                    log.warning("standing import of %s not checked: %s", r["id"], type(e).__name__)
                    continue
                new += not have or done == "moved up"
                if done:
                    log.info("standing import of %s: %s", r["id"], done)
                    if done == "none stands":
                        self.state.kv_set(db, f"stand_tried:{r['id']}", now)

    def _unmended(self, db) -> set:
        """The files a check found lost that nothing has mended yet: on the re-download flow's list or being swapped."""
        rd = self.redownloader()
        return ({id for id, e in rd.pending(db).items() if not held(e)} if rd else set()) | self.night_swaps

    def _night_swaps(self, db, lost, info, page=False):
        """The rows a check confirmed lost (a piece on no provider and no live twin) that can be
        swapped now. Each is swapped in its own thread through `_replace_one` (the old stub stays,
        as for every swap); when the swap does not happen the row goes the way it did before, to
        the re-download flow. Returns the rows left for that flow now. The nightly check swaps for
        a PROVEN backup when no PAR2 repair could mend the file and nobody plays or downloads it.
        A play-screen open (`page`) swaps for the best backup on the list, proven or not (`choose`
        proves it on the spot), ahead of a PAR2 repair, with a small head so it beats the play
        button; a viewer on the file makes it wait (`_page_swap_retry`), never refuse."""
        if not lost:
            return lost
        no = ("a provider could not be asked" if info.get("provider_trouble") else "swaps are off" if not self._replace_on() else
              # a mass loss is the re-download flow's guard to judge (a bad night at a provider), not a night of swaps
              "many files lost a piece at once" if len({lr["id"] for lr in lost} | (set() if page else self._unmended(db)))
              > self.cfg.redownload_max else "")
        if no:
            if page:
                log.warning("play-screen open: %s: a piece is on no copy, no swap: %s", ", ".join(lr["id"][:8] for lr in lost), no)
            return lost
        rest, now = [], self.clock()
        why = ("a play-screen open found a piece on no copy, a backup takes over" if page
               else "the nightly check: a piece is on no copy, a proven backup takes over")
        for lr in lost:
            id, mine = lr["id"], False
            back = self._flag_only(id)
            with self.mu:
                if id in self.night_swaps:
                    continue  # a swap runs or waits for its viewer: it hands the row on itself if it fails
                busy = id in self.replacing or id in self.promote_running and not back \
                    or id in self.demote_running or id in self.switching
                self.night_swaps.add(id)  # taken with the look: the night and a page open never both start one
            try:
                row = self.state.get(db, id)
                small = ops.is_small(self.cfg.manifests, id)  # a whole copy now, not a repair some night
                no = ("another job has the file" if busy else
                      f"its state is {row and row['state']}" if row is None or row["state"] != "offloaded" and not back else
                      "a torrent has the same file" if not small and torrent.twin_of(db, id) else
                      "no good other release is on record" if not (
                          self._page_backup(db, row) if page else backups.best_proven(db, row, self.state) is not None) else
                      "a repair could mend it" if not page and not small
                      and not backups.par2_ruled_out(db, row, ops._read_restore_nzb, now, self.state) else "")
                ok = not no
                watched = ok and self._someone_watching(row, now, swap=True)
                if page and (no or watched):
                    log.warning("play-screen open: %s: a piece is on no copy, no swap: %s", id[:8], no or "somebody plays it, tried again later")
                mine = ok and (page or not watched)
                if mine and watched:
                    self._page_park(db, lr, info, why)
                elif mine:
                    if back:
                        self.swap_first.add(id)
                    self._spawn(lambda lr=lr: self._swap_lost(lr, info, why, page))
            except Exception as e:  # noqa: BLE001  # one row's trouble never ends the check: the old way takes it
                log.error("%s: the swap for a lost file was not started (%s)", id, type(e).__name__)
                mine = False
                with self.mu:
                    self.page_wait.pop(id, None)
                self._page_wait_save(db, id)
            if not mine:
                with self.mu:
                    self.night_swaps.discard(id)
                rest.append(lr)
        return rest

    def _page_backup(self, db, row) -> bool:
        """The list holds a backup that has not failed its proof."""
        return any(not (e.get("proven") and not e["proven"].get("ok")) for e in backups.load(db, row, self.state))

    def _swap_lost(self, lr, info, why, page):
        """One lost row's swap (own thread, `id` in night_swaps). True swapped. Not swapped: a page-open
        swap that was only deferred (nobody tried: a viewer, or a busy row) waits and stays in
        night_swaps; any other failure goes to the re-download flow, as the nightly's always did."""
        id, parked, done = lr["id"], False, False
        try:
            while id in self.swap_first and self._flag_only(id) and not self.stop.is_set():
                self.stop.wait(0.25)  # its promote ends at the next chunk; a viewer who comes keeps it
            if id in self.swap_first and (self.state.get(self._open(), id) or {}).get("state") != "offloaded":
                log.info("%s: no swap, its download went on or is complete", id[:8])
                return False
            if not self._still_lost(lr):
                return False  # nothing is lost any more: no swap, and nothing for the re-download flow
            if self._replace_one(id, why, head_min_s=PAGE_HEAD_MIN_S if page else None):
                done = True
                with self.mu:
                    self.flagged.discard(id)
                self._kv_set(self._open(), "flagged", sorted(self.flagged))
                return True
            log.warning("%s: a piece is on no copy, no swap: the try did not go through (somebody plays it, or no release passed)", id[:8])
            db = self._open()
            row = self.state.get(db, id)
            # a try that ran sets the row's cooldown; a deferral and a busy row leave it due
            if page and row is not None and row["state"] == "offloaded" and self._replace_due(db, id) \
                    and not _test_row(id):
                parked = True
                self._page_park(db, lr, info, why)
                return False
            done = True
            self._hand_lost(db, [lr], info, page)
            return False
        except Exception as e:  # noqa: BLE001  # not swapped and not handed on yet: the old way still takes the row
            log.error("swap of %s failed: %s", id, type(e).__name__)
            if not done and not parked:
                self._hand_lost(self._open(), [lr], info, page)
            return False
        finally:
            with self.mu:
                self.swap_first.discard(id)
                if not parked:
                    self.night_swaps.discard(id)
                    self.page_wait.pop(id, None)
                elif id in self.page_wait:
                    self.page_wait[id]["busy"] = False
            if not parked:
                self._page_wait_save(self._open(), id)

    def _still_lost(self, lr) -> bool:
        """The second look right before a swap: the pieces the check found on no copy (`lr["ids"]`, at
        most 100) are asked for once more on every provider. False only when every provider answered
        and each piece is on one of them again; a provider that cannot be asked leaves the decision as
        it was. A decision made seconds ago is not looked at again (a page open's swap must beat the play
        button)."""
        ids = lr.get("ids")
        if not ids or self.deps.stat_ids is None or self.clock() - float(lr.get("ts") or 0) <= SWAP_LOOK_AGAIN_S:
            return True
        try:
            per = list(self.deps.stat_ids(ids).values())
            if not per or any(p["status"] == "unchecked" for p in per):
                return True
            gone = set(ids).intersection(*(p["missing_ids"] or () for p in per))
        except Exception as e:  # noqa: BLE001  # cannot tell: the decision stands
            log.warning("second look at %s failed: %s", str(lr["id"])[:8], type(e).__name__)
            return True
        if gone:
            return True
        log.warning("%s: the %d pieces the check found gone are back; no swap", lr["id"], len(ids))
        self.state.log_event(self._open(), lr["id"], "articles_back", {"articles": len(ids)})
        return False

    def _page_wait_save(self, db, id):
        """One kv key per row: a page open before the first pass, or another swap's thread, cannot write
        over the other rows' records."""
        with self.mu:
            w = {k: v for k, v in self.page_wait.get(id, {}).items() if k != "busy"}
        if w:
            self._kv_set(db, PAGE_WAIT_KEY + id, w)
            return
        f = getattr(self.state, "kv_del", None)
        try:
            if f is not None and self.cfg.apply:
                f(db, PAGE_WAIT_KEY + id)
        except Exception as e:  # noqa: BLE001  # read again after a restart, where the row's state ends it
            log.error("kv delete %s failed: %s", PAGE_WAIT_KEY, type(e).__name__)

    def _page_park(self, db, lr, info, why):
        """A page-open swap waits for the viewer to leave: tried again after PAGE_SWAP_RETRY, then after
        twice as long each time up to PAGE_SWAP_RETRY_MAX, until PAGE_SWAP_WAIT is over; then the
        re-download flow takes the row. Kept in kv, so a restart does not drop it."""
        now = self.clock()
        with self.mu:
            w = self.page_wait.setdefault(lr["id"], {"lr": lr, "info": info, "why": why,
                                                     "until": now + PAGE_SWAP_WAIT, "pause": PAGE_SWAP_RETRY})
            self._page_later(w, now)
        self._page_wait_save(db, lr["id"])

    @staticmethod
    def _page_later(w, now):
        w["next"], w["busy"] = now + w["pause"], False
        w["pause"] = min(2 * w["pause"], PAGE_SWAP_RETRY_MAX)

    def _page_swap_retry(self, db):
        """Start the swaps a viewer held up, once nobody has the file open. The swap's own 1 h
        deferral (kept so a viewer who comes and goes does not cost an import each minute) is lifted
        here, because this is where nobody watching is known; REPLACE_COOLDOWN_S is never set by a
        deferral, and the 1800 s page-check freshness only gates the STAT check, not this."""
        if self.stop.is_set():
            return  # a stop starts no swap
        now = self.clock()
        with self.mu:
            due = [(id, w) for id, w in self.page_wait.items() if not w["busy"] and now >= w["next"]]
        for id, w in due:
            row = self.state.get(db, id)
            if row is None or row["state"] != "offloaded" or now >= w["until"]:
                with self.mu:
                    self.page_wait.pop(id, None)
                    self.night_swaps.discard(id)
                self._page_wait_save(db, id)
                if row is not None and row["state"] == "offloaded":
                    self._hand_lost(db, [w["lr"]], w["info"])
                continue
            if self._someone_watching(row, now, swap=True):
                with self.mu:
                    self._page_later(w, now)
                self._page_wait_save(db, id)
                continue
            self.state.kv_del(db, f"substitute_defer:{id}")  # before `busy`: a write that fails leaves the entry due
            with self.mu:
                w["busy"] = True
            try:
                self._spawn(lambda w=w: self._swap_lost(w["lr"], w["info"], w["why"], True))
            except Exception:  # no thread: nothing would ever clear `busy`, and the row would wait for good
                w["busy"] = False
                raise

    def _lost_pass(self, db, now):
        """Every pass: lost rows are confirmed, restored or acted on. The confirming reads Usenet
        and can take minutes, so it runs in its own thread (one at a time) with its own connection;
        no new promote starts for a pending row meanwhile."""
        rd = self._redl if self._redl is not None else (
            self.redownloader() if self.cfg.apply else None)
        if rd is None:
            self.lost_hold = set()
            return
        try:
            self.lost_hold = set(rd.pending(db))
        except Exception as e:  # noqa: BLE001
            log.error("re-download retry failed: %s", type(e).__name__)
            return
        if not self.lost_hold and not self._kv_get(db, "redownloads", {}):
            return
        with self.mu:
            if self._lost_running:
                return
            self._lost_running = True

        def run():
            try:
                rd.retry_pending(self._open(), self.clock())
            except Exception as e:  # noqa: BLE001
                log.error("re-download retry failed: %s", type(e).__name__)
            finally:
                self._lost_running = False
        try:
            self._spawn(run)
        except Exception:  # no thread: the flag would end every later retry
            self._lost_running = False
            raise

    # ---- tierfs health the runner can see

    def _watch_tierfs(self):
        """A tierfs mount that answers an I/O error (a dead FUSE mount answers ENOTCONN) is one alert per
        outage; it is cleared when the mount answers again.  A mount that is merely absent is not this."""
        mount = self.cfg.tierfs_mount
        if not mount:
            return
        try:
            os.stat(mount)
            os.listdir(mount)
        except FileNotFoundError:
            return
        except OSError as e:
            why = f"the tierfs mount answers {type(e).__name__}"
            if not self.mount_dead:
                self.mount_dead = self.clock()
                self._alert("tierfs_mount_dead", "-", reason=why)
            elif self.clock() - self.mount_dead >= MOUNT_NEEDS_S and "mount" not in self.needs_open:
                # a tierfs that died is restarted by the supervisor within moments; this one was not
                needs.need(self, "tierfs_mount_dead", "-", "mount", "The file mount is not answering",
                           "Offloaded files cannot be read: the mount that serves them answers an error. "
                           "Only a restart of the mount or the host can fix it.", ("leave",), reason=why)
            return
        self.mount_dead = False
        needs.solved(self, "mount")

    def _bg_budget_alert(self, db):
        """tierfs writes the day's background read budget to a small file (day, spent_bytes, limit_bytes).
        When spent reaches the limit this raises bg_budget_spent once per day.  A missing or unreadable
        file raises nothing."""
        path = self.cfg.bg_budget_file
        if not path:
            return
        try:
            with open(path) as fh:
                b = json.load(fh)
            day, spent, limit = b["day"], b["spent_bytes"], b["limit_bytes"]
            if not isinstance(day, str) or not day or any(
                    isinstance(v, bool) or not isinstance(v, int) for v in (spent, limit)):
                return
        except (OSError, ValueError, KeyError, TypeError):
            return
        if limit <= 0 or spent < limit:
            return
        done = self.bg_alert_day or self._kv_get(db, "bg_budget_alerted", None)
        if done == day:
            return
        self.bg_alert_day = day
        self._kv_set(db, "bg_budget_alerted", day)
        self._alert("bg_budget_spent", "-", day=day, spent_bytes=spent, limit_bytes=limit,
                    reason="the background read budget is spent: Plex analysis reads fail until it renews")

    # ---- reading the world

    def _read_plex(self, now):
        """Returns (data dict, complete flag). `items` is None when unreadable."""
        idle = self.cfg.hot.idle_days * DAY
        ok = True
        data = {}
        self.read_failed = set()
        for name, fn in (("items", lambda: plex_watch.library_items()),
                         ("plays", lambda: plex_watch.play_history(now - idle)),
                         ("progress", lambda: plex_watch.in_progress()),
                         ("sessions", lambda: plex_watch.sessions()),
                         ("deck", lambda: plex_watch.on_deck())):
            try:
                data[name] = fn()
            except Exception as e:
                ok = False
                self.read_failed.add(name)
                data[name] = None if name == "items" else []
                log.error("plex read %s failed: %s: %s", name, type(e).__name__, e)
                escalate.note_plex_fault(e, fn="plex_watch." + name)
        return data, ok

    def _expected_plays(self, db, now) -> int:
        """How many plays last pass's history still holds inside the window now. The window
        slides, so a play that aged out is not a lost play: only the stored plays that are
        still inside it count. A database from before `history_times` falls back to the
        stored count."""
        times = self._kv_get(db, "history_times", None)
        if not isinstance(times, list):
            return int(self._kv_get(db, "history_count", 0) or 0)
        # a little slack at the edge: Plex and this clock may disagree by a pass
        edge = now - self.cfg.hot.idle_days * DAY + HISTORY_EDGE
        return sum(1 for t in times if isinstance(t, (int, float)) and t >= edge)

    def _own_plays(self, db, now, data, plays, synced):
        """Our own play record per rating key (history, in-progress, sessions, remote reads),
        kept in the state DB. The hot set sees the later of ours and Plex's, so a Plex
        history that was wiped cannot make a played file look idle. When Plex's history is
        empty or far shorter than last time, tonight's demotes are refused."""
        st = self.state
        seen = {}
        for p in plays:
            ts = p.get("viewedAt")
            if p.get("ratingKey") is not None and isinstance(ts, (int, float)):
                seen[str(p["ratingKey"])] = max(seen.get(str(p["ratingKey"]), 0), float(ts))
        for s_ in data["sessions"] or []:
            if s_.get("ratingKey") is not None:
                seen[str(s_["ratingKey"])] = float(now)
        for rk, ts in (synced.items() if isinstance(synced, dict) else ()):
            if isinstance(ts, (int, float)):
                seen[str(rk)] = max(seen.get(str(rk), 0), float(ts))
        stored = {}
        if getattr(st, "last_plays", None):
            try:
                if self.cfg.apply and seen:
                    st.merge_last_plays(db, seen)
                stored = st.last_plays(db)
            except Exception as e:
                log.error("own play record failed: %s", type(e).__name__)
        # the history check: only when Plex's history was read this pass
        self.history_ok = True
        if "plays" not in self.read_failed:
            times = sorted(float(p["viewedAt"]) for p in data["plays"] or []
                           if isinstance(p.get("viewedAt"), (int, float)))
            n = len(data["plays"] or [])
            expect = self._expected_plays(db, now)
            if expect > 0 and n < expect * (1 - HISTORY_DROP):
                self.history_ok = False
                start = next_night_start(now, self.cfg.window)
                if start not in self.history_alerted:
                    self.history_alerted.add(start)
                    msg = (f"Plex play history has {n} entries, was {expect}; no demotes until it "
                           "recovers. After a deliberate purge, reset with: DELETE FROM kv "
                           "WHERE key IN ('history_count', 'history_times')")
                    if self.cfg.apply:
                        needs.need(self, "history_shrunk", "-", "history", "Plex's play history shrank",
                                   "Plex now lists far fewer plays than before, so the automation moves no files off "
                                   "the library disk until it recovers. Check that Plex's history was not wiped.",
                                   ("leave",), reason=msg)
                    else:
                        log.error("dry run: %s", msg)
            else:
                needs.solved(self, "history")
                self._kv_set(db, "history_count", n)
                self._kv_set(db, "history_times", times)
        merged = dict(stored)
        for rk, ts in seen.items():
            merged[rk] = max(merged.get(rk, 0), ts)
        return [{"ratingKey": rk, "viewedAt": ts} for rk, ts in merged.items()]

    # ---- reads of local files (a download or sync of a file that is whole)

    def _atimes_load(self, db) -> dict:
        d = self._kv_get(db, "local_atimes", {})
        return {str(k): float(v) for k, v in d.items()} if isinstance(d, dict) else {}

    def _atimes_update(self, db, drop, put):
        """Drop and set entries of `local_atimes` in one atomic read-modify-write, so a note
        another thread or process made meanwhile (a promote or qualify rebasing its file)
        is not written over with a stale copy."""
        if not (drop or put) or not self.cfg.apply:
            return

        def fn(cur):
            cur = {str(k): float(v) for k, v in cur.items()} if isinstance(cur, dict) else {}
            for k in drop:
                cur.pop(k, None)
            cur.update(put)
            return cur

        f = getattr(self.state, "kv_update", None)
        try:
            if f is not None:
                f(db, "local_atimes", fn, {})
            else:
                self._kv_set(db, "local_atimes", fn(self._atimes_load(db)))
        except Exception as e:
            log.error("kv write local_atimes failed: %s", type(e).__name__)

    def _local_reads(self, db, now, rows, id_to_rk, added=None, plex_ok=False) -> dict:
        """{rating key: time} for whole files someone read since we last looked. tierfs sees
        only reads of an offloaded file; a download or sync of a file that is still whole
        leaves nothing but its access time. We note each whole file's access time, and a later
        one is a read, so it restarts the idle clock like a play. Our own reads (qualify,
        promote) are noted again as they end (`_rebase_atime`) and never count. A first sight
        of a file only notes its time, at once. A read within IMPORT_GRACE of the file's
        modification time or its row's creation is Plex analysing a new import and is only
        noted. A read is looked for every ATIME_EVERY, and only counts
        when the file system updates access times (relatime does, at most once a day per
        file, which is enough here).

        An access time cannot tell a player from a backup, hash, scrub or integrity tool that
        reads every file each night; counting those would restart every idle clock nightly
        and nothing would ever be offloaded. TIERING_ATIME_COUNTS decides: `plex` (default)
        never counts such a read: Plex's history, in-progress and sessions are the record of a
        play. When Plex could not be asked (`plex_ok` False) the read is also not noted, so
        the next pass with an answer judges it; the file stays local meanwhile. `always` keeps
        the old rule, for a library that is also played outside Plex. Any other value logs an
        error and acts as `always`."""
        raw = (os.environ.get("TIERING_ATIME_COUNTS") or "plex").strip().lower()
        if raw not in ("plex", "always"):
            if getattr(self, "_atime_mode_bad", None) != raw:
                self._atime_mode_bad = raw
                log.error("TIERING_ATIME_COUNTS must be plex or always; using always (files stay local)")
            raw = "always"
        always = raw == "always"
        skipped = 0
        # Between checks only a file we have not seen yet is looked at, to note its time:
        # a file that appears just after a check must not wait a whole interval for it.
        limited = self.atime_last is not None and now - self.atime_last < ATIME_EVERY
        if not limited:
            self.atime_last = now
        out: dict = {}
        with self.atime_mu:
            seen = self._atimes_load(db)
            ids = {r["id"] for r in rows}
            new = dict(seen)
            busy = self.promote_running | self.demote_running | self.reading
            for r in rows:
                id = r["id"]
                if r["state"] != "whole" or id in busy or (limited and id in seen):
                    continue
                found = self._find_disk(r)
                if len(found) != 1:
                    continue
                try:
                    ls = os.lstat(found[0])
                except OSError:
                    continue
                if not stat_mod.S_ISREG(ls.st_mode):
                    continue
                at = ls.st_atime
                base = seen.get(id)
                rk = id_to_rk.get(id) or r.get("rating_key")
                landed = max(ls.st_mtime, float((added or {}).get(str(rk)) or 0))
                if base is not None and at > base + ATIME_SLACK and at > landed + IMPORT_GRACE:
                    if not always and not plex_ok:
                        # Plex gave no answer this pass: neither count the read nor note it
                        # (the base stays), so the next pass with an answer judges it. The
                        # file stays local meanwhile (demotes are refused on an incomplete pass).
                        continue
                    if rk is not None and always:
                        out[str(rk)] = max(out.get(str(rk), 0.0), min(at, now))
                    else:
                        skipped += 1
                new[id] = self._arm_atime(found[0], ls)
            self._atimes_update(db, [k for k in seen if k not in ids],
                                {k: v for k, v in new.items() if seen.get(k) != v})
        for rk, ts in out.items():
            log.info("a read of a whole file (rk=%s) restarts its idle clock", rk)
        if skipped:
            log.info("%d whole-file reads not counted: Plex shows no play for them", skipped)
        return out

    def _arm_atime(self, path, ls) -> float:
        """Put a whole file's access time back to its modification time and return the time
        to note. relatime only updates an access time that is not newer than the file's
        change times, so after a read it would ignore the next one for a day; set back, the
        next read of any kind shows. Only the access time and the change time of the entry
        move, never its content or modification time. A dry run leaves the file alone."""
        at = ls.st_atime
        if at > ls.st_mtime + ATIME_SLACK and self.cfg.apply:
            try:
                os.utime(path, ns=(ls.st_mtime_ns, ls.st_mtime_ns))
                return ls.st_mtime
            except OSError:
                pass
        return at

    def _rebase_atime(self, db, id):
        """Note a whole file's access time after a read of our own, so it is not mistaken
        for someone else's."""
        try:
            row = self.state.get(db, id)
            found = self._find_disk(row) if row else []
            if len(found) != 1:
                return
            ls = os.lstat(found[0])
            if not stat_mod.S_ISREG(ls.st_mode):
                return
            with self.atime_mu:
                self._atimes_update(db, (), {id: self._arm_atime(found[0], ls)})
        except Exception as e:
            log.error("noting an access time failed: %s", type(e).__name__)

    # ---- reconcile and bad chunks

    def _arrs(self):
        """The arr clients (redownload.Arrs), or None when none are set or one cannot be built."""
        if self.deps.arrs is None:
            return None
        try:
            return self.deps.arrs()
        except Exception as e:  # noqa: BLE001
            log.error("arr clients not usable: %s", type(e).__name__)
            return None

    def _gone_clear(self, db, id):
        """L is back (or the row moved on): its missing-since mark goes."""
        self.gone_next.pop(id, None)
        if self.cfg.apply and id in self._gone_load(db):
            g = dict(self._gone_load(db))
            g.pop(id, None)
            self._kv_set(db, "l_gone_since", g)
            self._gone_cache = g

    def _gone_load(self, db) -> dict:
        if getattr(self, "_gone_cache", None) is None:
            g = self._kv_get(db, "l_gone_since", {})
            self._gone_cache = {str(k): float(v) for k, v in g.items()} if isinstance(g, dict) else {}
        return self._gone_cache

    def _l_gone(self, db, row, now, budget) -> bool:
        """An offloaded row whose L is missing from its recorded path. Asks the arrs where
        they have the item now (by its identity, never a guess at a name): if the file
        there is the tierfs symlink of this id, the row's lib_path follows it. Else, with
        the arr answering that it has no file and nothing queued, the row is marked gone
        once L has been missing for TIERING_L_GONE_DAYS. Nothing else is touched: no stub,
        no remote data, no link. Returns True when it used one of the pass's lookups."""
        id, cfg = row["id"], self.cfg
        arrs = self._arrs()
        if arrs is None or not hasattr(arrs, "locate"):
            self._once("l_missing", id, lib_path=row.get("lib_path"))
            return False
        gone = self._gone_load(db)
        if id not in gone:
            gone[id] = now
            self._kv_set(db, "l_gone_since", gone)  # (a dry run keeps it in memory only)
        since = gone.get(id, now)
        used = False
        if cfg.l_gone_days > 0 and now - since >= cfg.l_gone_days * DAY:
            self._gone_overdue += 1  # counted before the lookup budget, for the mass guard
        if now >= self.gone_next.get(id, 0.0):
            if budget[0] <= 0:
                return False  # this pass's lookups are spent; the next pass goes on
            self.gone_next[id] = now + GONE_LOOKUP_EVERY
            used = True
            try:
                loc = arrs.locate(row)
            except Exception as e:  # noqa: BLE001  # an arr that does not answer says nothing
                log.warning("%s: L is missing and an arr did not answer (%s)", id, type(e).__name__)
                loc = None
            if loc is not None and self._l_moved(db, row, loc):
                self._gone_clear(db, id)
                return used
            if loc is not None and self._l_superseded(db, row, loc):
                self._gone_clear(db, id)
                return used
            self._gone_verdict[id] = loc  # kept for the grace check below
        self._once("l_missing", id, lib_path=row.get("lib_path"))
        loc = self._gone_verdict.get(id)
        days = cfg.l_gone_days
        if (days > 0 and loc is not None and not loc["paths"] and not loc["has_file"]
                and not loc["queued"] and now - since >= days * DAY):
            self._gone_due.append((row, since, loc))
        return used

    def _want_relocate(self, db, id) -> bool:
        """A player waits on `id` and its L is not at the row's lib_path: the arr probably
        renamed or moved it, and the hourly lookup has not seen that yet. Ask the arrs about
        this one row now (`locate`, the same call `_l_gone` makes) and let `_l_moved` follow
        the link, so the promote that follows starts from the right path. Bounded: once per
        row per WANT_LOCATE_SPACING, WANT_LOCATE_PER_HOUR in all; never a sweep. Returns True
        when lib_path moved. Never raises."""
        try:
            row = self.state.get(db, id)
            if (not row or row["state"] != "offloaded" or not row.get("lib_path")
                    or not self.cfg.apply or self._find_disk(row)):
                return False
            now = self.clock()
            with self.mu:
                while self.want_locate_log and now - self.want_locate_log[0] > 3600.0:
                    self.want_locate_log.popleft()
                if (now < self.want_locate_next.get(id, 0.0)
                        or len(self.want_locate_log) >= WANT_LOCATE_PER_HOUR):
                    return False
                self.want_locate_next[id] = now + WANT_LOCATE_SPACING
                self.want_locate_log.append(now)
            arrs = self._arrs()
            if arrs is None or not hasattr(arrs, "locate"):
                return False
            loc = arrs.locate(row)
            if loc is not None and self._l_moved(db, row, loc):
                self._gone_clear(db, id)
                log.warning("%s: a player waited on a moved file; lib_path followed the arr", id)
                return True
        except Exception as e:  # noqa: BLE001  # the promote goes on as it would have
            log.warning("%s: looking up the moved file failed (%s)", id, type(e).__name__)
        return False

    def _l_moved(self, db, row, loc) -> bool:
        """The arr's file for this row is a tierfs symlink of this id at another path: follow it."""
        id = row["id"]
        for share in loc["paths"]:
            if share == row.get("lib_path"):
                continue
            found = self._find_disk({"lib_path": share})
            if len(found) != 1:
                continue
            try:
                got = os.readlink(found[0])
            except OSError:
                continue
            ext = os.path.splitext(share)[1]
            if os.path.basename(got) != f"{id}{ext}":
                continue
            other = self.state.by_path(db, share)
            if other is not None and other["id"] != id:
                log.warning("%s: its link is at a path another row holds; not moving it", id)
                return False
            if not self.cfg.apply:
                log.warning("dry run: would point %s at the path the arr has its link at", id)
                return True
            old = row.get("lib_path")
            if not self.state.update_if(db, id, "offloaded", lib_path=share):
                return False
            self.state.log_event(db, id, "l_moved", {"from": old, "to": share})
            log.warning("%s: the arr moved its link; lib_path follows", id)
            try:
                self.state.note_only_follow(db, old, share)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: the allowlist could not follow the row (%s)", id, type(e).__name__)
            return True
        return False

    def _follow_arr_path(self, db, row, share):
        """L was put back at the path the arr's own record names: lib_path follows."""
        id, old = row["id"], row.get("lib_path")
        other = self.state.by_path(db, share)
        if other is not None and other["id"] != id:
            self._once("arr_detached_stuck", id)
            return
        if self.state.update_if(db, id, "offloaded", lib_path=share):
            self.state.log_event(db, id, "l_moved", {"from": old, "to": share})
            try:
                self.state.note_only_follow(db, old, share)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: the allowlist could not follow the row (%s)", id, type(e).__name__)

    def _l_superseded(self, db, row, loc) -> bool:
        """An arr upgrade at another file name: L is missing from the row's path and the arr's
        file for the item is a real local file elsewhere (not a link of tierfs). The row can
        never be promoted back over it, so it is retired at once: failed / "L replaced", then its
        stub, manifest, chunk list and NZB are removed (`_orphan_one`; whatever it keeps, the grace
        loop retries). The new file is never touched; register adds it as a row of its own."""
        id = row["id"]
        if id in self.promote_running or id in self.demote_running or _unlinked(row):
            return False
        if row.get("lib_path") in loc["paths"]:
            return False  # an arr still lists the row's own path (a second instance has the real file)
        cands = self._superseded_candidates(row, loc)
        if cands is None:
            return False  # the instance that held L lists no file: its import may be pending
        for share in cands:
            if share == row.get("lib_path"):
                continue
            found = self._find_disk({"lib_path": share})
            if len(found) != 1:
                continue
            try:
                ls = os.lstat(found[0])
            except OSError:
                continue
            if not stat_mod.S_ISREG(ls.st_mode) or ls.st_size <= 0:
                continue  # a link, a directory or an empty file is no replacement
            if not self.cfg.apply:
                log.warning("dry run: would retire %s, the arr upgraded it to another file", id)
                return True
            n = getattr(self, "_superseded_n", 0)
            seen = max(n + 1, getattr(self, "_missing_n", 0))
            if seen >= GONE_MASS:  # many at once is a missing disk or a library move, not upgrades
                self._once("l_superseded_mass", "all", rows=seen)
                log.error("%d rows are without an L in one pass; none is retired as upgraded", seen)
                return False
            self._superseded_n = n + 1
            if not self.state.update_if(db, id, "offloaded", state="failed",
                                        restore_note="L replaced"):
                return False
            self.state.log_event(db, id, "l_superseded", {"size": int(ls.st_size), "path": share})
            log.warning("%s: the arr upgraded it to another file; row retired", id)
            cur = self.state.get(db, id)
            try:
                if cur is not None and self.cfg.orphan_grace_days > 0:  # 0 = no cleanup, ever
                    self._orphan_one(db, cur)
            except Exception as e:  # noqa: BLE001  # the grace loop tries again
                log.error("orphan %s: cleanup failed: %s", id, type(e).__name__)
            return True
        return False

    @staticmethod
    def _superseded_candidates(row, loc):
        """The file paths that may have replaced L, judged only by the arr instance(s) whose item
        folder (the movie's, or the series') holds L's path: an HD and a 4K instance keep the same
        title in different folders, and the other one listing no file (a 4K copy never fetched)
        says nothing about this L. None when such an instance lists no file (its import may still
        be pending). When no instance's folder holds L (an arr that moved the folder, or a locate
        without per-instance items), any instance listing no file stops it, as before."""
        lib = row.get("lib_path") or ""
        items = loc.get("items")
        if items:
            owners = [it for it in items if it.get("folder") and (
                lib == it["folder"] or lib.startswith(it["folder"].rstrip("/") + "/"))]
            if owners:
                if any(not it.get("path") for it in owners):
                    return None
                return [it["path"] for it in owners]
        if loc.get("no_file"):
            return None
        return list(loc["paths"])

    # ---- arr imports of an offloaded file (the arr's recycle bin)

    @staticmethod
    def _row_key(row):
        if row.get("kind") == "movie" and row.get("imdb_id"):
            return ("movie", str(row["imdb_id"]).lower())
        if (row.get("kind") == "episode" and row.get("tvdb_id") and row.get("season") is not None
                and row.get("episode") is not None):
            return ("episode", str(row["tvdb_id"]), int(row["season"]), int(row["episode"]))
        return None

    def _tierfs_ok(self) -> bool:
        try:
            from . import notify as notify_mod
            return bool(notify_mod.tierfs_healthy())
        except Exception:  # noqa: BLE001
            return False

    def _detached_load(self, db):
        """The record of Ls taken away for an import. None when it cannot be read: nothing is then
        written back over it, and no row with a missing L is judged."""
        f = getattr(self.state, "kv_get", None)
        if f is None:
            return {}
        try:
            d = f(db, "arr_detached", {})
        except Exception as e:  # noqa: BLE001
            log.error("kv read arr_detached failed: %s", type(e).__name__)
            return None
        return dict(d) if isinstance(d, dict) else {}

    def _stuck_load(self, db):
        """The queue entries given up on. None when it cannot be read (nothing is then written)."""
        f = getattr(self.state, "kv_get", None)
        if f is None:
            return {}
        try:
            d = f(db, "arr_import_stuck", {})
        except Exception as e:  # noqa: BLE001
            log.error("kv read arr_import_stuck failed: %s", type(e).__name__)
            return None
        return dict(d) if isinstance(d, dict) else {}

    def _dirs_like(self, path) -> bool:
        """Make the missing folders above `path` (a disk path) with the mode and owner of the
        nearest folder that exists; True when the folder of `path` exists after it. Never at or
        above the share's top folder on its disk (the disk prefix of TIERING_PATH_MAP), which must
        exist: a disk that is not mounted is an empty mount point, and folders made there (and L
        in them) land on the root filesystem, hidden once the disk is mounted again."""
        top = None
        if self.cfg.path_map:
            tops = [os.path.normpath(disk) for _share, disk in self.cfg.path_map
                    if path == disk or path.startswith(disk.rstrip("/") + "/")]
            if not tops:
                return os.path.isdir(os.path.dirname(path))  # no disk of ours: nothing is made
            top = max(tops, key=len)
        d = os.path.dirname(path)
        todo = []
        while d and not os.path.isdir(d):
            if top is not None and not d.startswith(top.rstrip("/") + "/"):
                log.error("the top folder of a disk is missing (not mounted?): no folder is made")
                return False
            todo.append(d)
            nd = os.path.dirname(d)
            if nd == d:
                return False
            d = nd
        try:
            ref = os.stat(d)
        except OSError:
            return False
        for m in reversed(todo):
            try:
                os.mkdir(m)
                os.chmod(m, stat_mod.S_IMODE(ref.st_mode))
                try:
                    os.chown(m, ref.st_uid, ref.st_gid)
                except OSError:
                    pass  # not root: the owner stays whoever made it
            except FileExistsError:
                continue
            except OSError:
                return False
        return os.path.isdir(os.path.dirname(path))

    def _own_disk_path(self, share):
        """The disk path for a share path whose folder exists on exactly one disk, even though
        the file is not there; None when that is not clear."""
        if not share:
            return None
        if not self.cfg.path_map:
            d = os.path.dirname(share)
            return share if os.path.isdir(d) else None
        d = paths.disk_paths(os.path.dirname(share), self.cfg.path_map, exists=os.path.isdir)
        return os.path.join(d[0], os.path.basename(share)) if len(d) == 1 else None

    def _arr_imports(self, db, rows, now):
        """A finished download waits in an arr's queue to replace an offloaded file. The arr
        moves the old file into its recycle bin first, and for a link into the tierfs mount that
        answers 500 (or reads the whole file back through tierfs). So L is taken away before the
        import (it is only a link; stub, manifest and NZB stay) and put back when no import came:
        the arr still lists the old file and nothing waits any more, after ARR_RELINK_AFTER, or
        after ARR_RELINK_GIVE_UP whatever the arr says. Works the same with the bin off. One
        queue read per arr per ARR_IMPORT_EVERY; never raises."""
        if not self.cfg.apply:
            return
        try:
            self._arr_imports_inner(db, rows, now)
        except Exception as e:  # noqa: BLE001
            log.warning("arr import check failed: %s", type(e).__name__)

    def _real_file_at(self, share) -> bool:
        """A regular, non-empty file (not a link) at this share path on exactly one disk."""
        if not share:
            return False
        found = self._find_disk({"lib_path": share})
        if len(found) != 1:
            return False
        try:
            ls = os.lstat(found[0])
        except OSError:
            return False
        return stat_mod.S_ISREG(ls.st_mode) and ls.st_size > 0

    def _someone_watching(self, row, now, swap=False) -> bool:
        """A Plex session saw the file lately, or something has the stub or L's target open. `swap`: an
        open that is no viewer's (_open_idle) does not count."""
        if self._is_watched(row["id"], now):
            return True
        if self.deps.open_holders is None:
            return False
        paths = [row.get("stub_path")]
        try:
            paths.append(os.readlink(self._find_disk(row)[0]))
        except (OSError, IndexError):
            pass
        for p in paths:
            if not p:
                continue
            try:
                if self.deps.open_holders(p):
                    return not (swap and self._open_idle(row["id"], now))
            except Exception:  # noqa: BLE001
                return True  # not sure: not now
        self.open_since.pop(row["id"], None)
        return False

    def _open_idle(self, id, now) -> bool:
        """The row's file is open and was at every look for STUB_OPEN_CAP_S, with no want and no live session seen
        in that time: not a viewer. tierfs sends a want at the first read a Plex streaming process makes of any
        part of a file (a play, a sync) and at each part it then misses, and a session Plex lists is a want
        too (_session_wants), so what is left is a handle nobody plays through: one left behind, a scanner,
        a copy job. The swap still asks Plex itself before it starts and before it commits (_plex_idle)."""
        o = self.open_since.get(id)
        if o is None or now - o[1] > WATCHED_TTL:  # not looked at for this long: it may be another open by now
            o = self.open_since[id] = [now, now]
        o[1] = now
        return now - o[0] >= STUB_OPEN_CAP_S

    def _arr_imports_inner(self, db, rows, now):
        if now < self.arr_import_next:
            return
        arrs = self._arrs()
        if arrs is not None and not hasattr(arrs, "import_waiting"):
            arrs = None
        # None: the queue could not be read, or no arr client can be built (a bad key or URL after
        # a restart). Nothing is detached then, and a detached L is put back at the give-up
        waiting = None
        if arrs is not None:
            try:
                waiting = list(arrs.import_waiting())
            except Exception as e:  # noqa: BLE001  # an arr that does not answer says nothing
                log.warning("arr import queue unreadable (%s)", type(e).__name__)
        self.arr_import_next = now + ARR_IMPORT_EVERY
        det = self._detached_load(db)
        if det is None:
            return  # the record cannot be read: nothing is detached, nothing written over it
        stuck = self._stuck_load(db)
        stuck_ok = stuck is not None  # an unreadable record is never written over, nothing detached
        stuck = stuck if stuck_ok else {}
        by_id = {r["id"]: r for r in rows}
        if waiting is not None and stuck_ok:
            live = {w["dl"] for w in waiting}
            if any(k not in live for k in stuck):  # the queue entry went: it may be tried again
                stuck = {k: v for k, v in stuck.items() if k in live}
                self._kv_set(db, "arr_import_stuck", stuck)
            for row in rows:
                id = row["id"]
                if (row["state"] != "offloaded" or id in det or id in self.promote_running
                        or id in self.demote_running or self._on_its_way(id)):
                    continue
                key = self._row_key(row)
                if key is None:
                    continue
                # only the arr instance whose file IS this L has an import that would recycle it
                mine = [w for w in waiting if w["key"] == key and w["path"]
                        and w["path"] == row.get("lib_path") and w.get("state") != "importing"]
                if not mine or not self._l_is_symlink_ours(row):
                    continue
                w = next((w for w in mine if w["dl"] not in stuck), None)
                if w is None:  # one give-up per queue entry: it lingers, so alert, never detach again
                    self._once("arr_import_stuck", id)
                    continue
                if self._someone_watching(row, now):
                    continue  # a player has it: L stays, the next poll tries again
                link = self._l_link(row)
                if link is None:  # L went while this poll decided: the put-backs below still run
                    continue
                path, target = link
                # the record is written (and read back) BEFORE the unlink: a crash in between
                # leaves a record whose path still exists (dropped next pass), never a missing L
                # nobody knows about; a write that failed means L is not touched at all
                # the instance is kept by its stable name and the item by the title's identity
                # too: an index or an id alone names another title after the URL list changes
                det[id] = {"path": path, "target": target, "ts": now, "dl": w["dl"],
                           "inst": list(w["inst"]), "ident": w.get("ident") or "",
                           "item": w["item"], "key": list(w["key"]), "folder": w.get("folder"),
                           "kind": row.get("kind")}
                if not self._kv_set_confirmed(db, "arr_detached", det):
                    det.pop(id, None)
                    self._once("arr_detach_unrecorded", id)
                    continue
                if self._detach_l(row) is None:
                    det.pop(id, None)
                    self._kv_set(db, "arr_detached", det)
                    continue
                try:
                    self.state.log_event(db, id, "arr_import_detach", {})
                except Exception as e:  # noqa: BLE001  # L is away and recorded: it is put back later
                    log.warning("%s: detach event not logged (%s)", id, type(e).__name__)
                log.warning("%s: an arr import waits for it; L taken away until the import ran", id)
        changed = False
        for id, ent in list(det.items()):
            row = by_id.get(id) or self.state.get(db, id)
            drop = False
            if row is None or row["state"] != "offloaded":
                drop = True
            elif os.path.lexists(ent["path"]):
                drop = True  # the arr's file (or L itself) is there: reconcile deals with it
            else:
                age = now - ent["ts"]
                if ent.get("dl"):  # any record of it in a non-final state (importing too) waits
                    mine = [w for w in (waiting or []) if w["dl"] == ent["dl"]]
                else:
                    mine = [w for w in (waiting or []) if w["key"] == self._row_key(row)]
                still = waiting is not None and bool(mine)
                importing = any(w.get("state") == "importing" for w in mine)
                # an entry that waits and does not import 30 min after L went is not blocked by L
                # (the arr re-checks ImportBlocked every minute): L comes back, the entry is given up
                due = age >= ARR_RELINK_GIVE_UP or (age >= ARR_RELINK_AFTER and waiting is not None
                                                    and not importing)
                if due:
                    lib = row.get("lib_path")
                    st, own, folder = self._detached_item(arrs, row, ent)
                    relinked = False
                    if st == "file" and own != lib and self._real_file_at(own):
                        # the import ran at another name: judged by this instance's file alone
                        drop = True
                        try:
                            self._l_superseded(db, row, {"paths": [own], "has_file": True,
                                                         "queued": False})
                        except Exception as e:  # noqa: BLE001  # reconcile judges it again
                            log.warning("%s: retiring the upgraded row failed (%s)", id, type(e).__name__)
                    elif not self._tierfs_ok():
                        pass  # never a link into a mount that is down: tried again next time
                    elif st == "gone" and not os.path.isdir(os.path.dirname(ent["path"])):
                        drop = True  # the instance itself says the item is deleted: the delete flow
                    elif st == "unknown" and age < ARR_RELINK_GIVE_UP:
                        pass  # the instance did not answer: tried again next time
                    else:
                        # only a 404 for the item is a delete. A missing folder (the arr's empty-
                        # folder scan, a cleanup job) is made again with its parent's mode and owner.
                        # "mismatch" (the instance or its item is not the one recorded) is put back
                        # at lib_path: nothing another title says is used
                        dest, follow = ent["path"], None
                        share = self._arr_moved_to(db, row, ent, st, own, folder)
                        if share:
                            dest, follow = self._own_disk_path(share), share
                        if self._dirs_like(dest):
                            try:
                                os.symlink(ent["target"], dest)
                                relinked = True
                            except FileExistsError:
                                relinked = True
                            except OSError as e:
                                log.error("%s: could not put L back: %s", id, type(e).__name__)
                        if relinked:
                            drop = True
                            if follow:
                                self._follow_arr_path(db, row, follow)
                            else:
                                self.state.log_event(db, id, "arr_import_relinked", {})
                            log.warning("%s: no import came; L put back", id)
                            if ent.get("dl") and (still or age >= ARR_RELINK_GIVE_UP) and stuck_ok:
                                stuck[ent["dl"]] = now  # its queue entry lingers: not detached again
                                self._kv_set(db, "arr_import_stuck", stuck)
                                self._once("arr_import_stuck", id)
                    if not drop and age >= ARR_RELINK_GIVE_UP:
                        self._once("arr_detached_stuck", id)  # past the give-up and still not back
            if drop:
                det.pop(id, None)
                changed = True
        if changed:
            self._kv_set(db, "arr_detached", det)

    def _detached_item(self, arrs, row, ent):
        """What the instance that held the import says now about its item, judged from that
        instance alone: (state, file path, item folder), as `Arrs.item_state`. "unknown" when no
        arr can be asked; "mismatch" when the record does not name the instance and the title."""
        if arrs is None or not hasattr(arrs, "item_state"):
            return "unknown", None, None
        if ent.get("item") is None or ent.get("inst") is None:
            return "unknown", None, None
        if not ent.get("ident") or not ent.get("key"):
            return "mismatch", None, None
        kind = ent.get("kind") or row.get("kind")
        try:
            got = arrs.item_state(tuple(ent["inst"]), kind, ent["item"], ident=ent["ident"],
                                  key=tuple(ent["key"]))
        except Exception as e:  # noqa: BLE001
            log.warning("%s: the arr did not answer for its item (%s)", row.get("id"), type(e).__name__)
            return "unknown", None, None
        return tuple(got) + (None,) * (3 - len(got))

    def _arr_moved_to(self, db, row, ent, st, own, folder):
        """The share path where L goes back when the arr moved the item's folder while L was away
        (None: back at its own path). With the file record kept, the arr's own path; with it
        dropped by a rescan ("nofile"), L's place inside the arr's new folder, once the old folder
        is gone. Only a path whose folder is on exactly one disk, free, and no other row's."""
        lib = row.get("lib_path") or ""
        share = None
        if st == "file" and own and own != lib:
            share = own
        elif st == "nofile" and folder and lib:
            old = ent.get("folder") or (os.path.dirname(lib) if ent.get("kind") == "movie" else None)
            if (old and os.path.normpath(folder) != os.path.normpath(old)
                    and not os.path.isdir(os.path.dirname(ent["path"]))):
                rel = os.path.relpath(lib, old)
                if rel != "." and not rel.startswith(".."):
                    share = os.path.join(folder, rel)
        if not share:
            return None
        alt = self._own_disk_path(share)
        if not alt or os.path.lexists(alt):
            return None
        by_path = getattr(self.state, "by_path", None)
        try:
            other = by_path(db, share) if by_path else None
        except Exception:  # noqa: BLE001
            return None
        if other is not None and other.get("id") != row["id"]:
            return None
        return share

    def _gone_finish(self, db, now):
        """The rows `_l_gone` found past the grace: mark them gone, once each, and alert. Many
        at once is not a set of deletions (a disk that is not mounted looks the same): none."""
        due, self._gone_due = self._gone_due, []
        overdue, self._gone_overdue = self._gone_overdue, 0
        if not due:
            return
        # counted over every row past the grace, not only the ones the arrs were asked about
        # this pass: after a restart the lookups come back 10 a pass, and a guard on `due`
        # alone would mark a missing disk's rows 10 at a time
        if max(overdue, len(due)) >= GONE_MASS:
            self._once("l_gone_mass", "all", rows=max(overdue, len(due)))
            log.error("%d rows have had no L for over %g days; this looks like a missing "
                      "disk, not deletions: none is marked", max(overdue, len(due)),
                      self.cfg.l_gone_days)
            return
        for row, since, _loc in due:
            id = row["id"]
            if id in self.promote_running or id in self.demote_running:
                continue
            arrs = self._arrs()  # the verdict is asked again now, not taken from an hour ago
            try:
                loc = arrs.locate(row)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: not marked gone: an arr did not answer (%s)", id, type(e).__name__)
                continue
            self._gone_verdict[id] = loc  # the fresh answer stands until the next hourly lookup
            if (loc is None or loc["paths"] or loc["has_file"] or loc["queued"]
                    or self._find_disk(row)):
                continue
            if not self.cfg.apply:
                log.warning("dry run: would mark %s gone, no L for %.1f days", id,
                            (now - since) / DAY)
                continue
            if self.state.update_if(db, id, "offloaded", state="failed", restore_note=GONE_NOTE):
                self.state.log_event(db, id, "l_gone", {
                    "since": since, "days": round((now - since) / DAY, 1),
                    "reason": "no link for this id in the arr's path and the arr has no file "
                              "or queue entry for the item"})
                self._once("l_gone", id, days=round((now - since) / DAY, 1))
                self._gone_clear(db, id)
                log.warning("%s: its L is gone; no longer managed (stub and remote data kept)", id)

    def _retry_scans(self, db=None):
        """Arr commands and Plex scans that notify deferred because tierfs or AltMount was not
        healthy (kept in the state db too): tried again now, before Plex is read."""
        try:
            from . import notify as notify_mod
            res = notify_mod.retry_pending_scans(db=db)
            if res:
                log.info("deferred scans: %s", ", ".join(  # never a folder name: it holds a title
                    f"{'plex folder' if k.startswith('/') else k} {v}" for k, v in res.items()))
        except Exception as e:  # noqa: BLE001
            log.warning("deferred scans: %s", type(e).__name__)

    def _torrent_janitor(self, db, now):
        """Hourly: remove torrents this runner started once their seeding meets the tracker's
        rule (torrent.janitor never removes one sooner, so no hit-and-run); and start a small search for torrent copies."""
        if not self.cfg.apply or now < getattr(self, "_torrent_janitor_at", 0.0):
            return
        self._torrent_janitor_at = now + 3600.0
        try:
            cfg = torrent.load_cfg()
            if cfg is not None:
                t = getattr(self, "_torrent_scan_t", None)
                if not self.stop.is_set() and (t is None or not t.is_alive()):
                    # not _spawn: join() would hold a stop for minutes; scan stores each row as it is answered
                    self._torrent_scan_t = threading.Thread(target=self._torrent_scan, args=(cfg,), name="torrent-scan", daemon=True)
                    self._torrent_scan_t.start()
                for id in torrent.janitor(db, cfg):
                    log.info("%s: torrent seeded to the rule; removed from Deluge", id)
        except Exception as e:  # noqa: BLE001
            log.warning("torrent janitor: %s", type(e).__name__)

    def _torrent_scan(self, cfg):
        """Looks for torrent copies of a few offloaded rows (metadata only), on its own thread and connection."""
        try:
            db = self._open()
            try:
                found = [id for id, title in torrent.scan(db, cfg).items() if title]
                low = [id for id, n in torrent.check_seeders(db, cfg).items() if n < torrent.SEEDERS_MIN]
            finally:
                db.close()
            if found:
                log.info("torrent copies found for %s", ", ".join(found))
            if low:
                log.warning("few torrent seeders: %s is to be brought back whole", ", ".join(low))
        except Exception as e:  # noqa: BLE001  # the next hour asks again
            log.warning("torrent scan: %s", type(e).__name__)

    def _reconcile(self, db, rows, now):
        self._arr_imports(db, rows, now)
        detached = self._detached_load(db)  # once per pass
        unknown = detached is None  # unreadable: no row with a missing L is judged this pass
        detached = detached or {}
        budget = [GONE_LOOKUPS_PER_PASS]
        # counted before the lookup budget: this many rows without an L at once is a missing disk
        # or a library move, never a batch of upgrades (`_l_superseded` retires none then)
        disks = {r["id"]: self._find_disk(r) for r in rows
                 if r["state"] == "offloaded" and r["id"] not in detached and not _unlinked(r)}
        self._missing_n = sum(1 for f in disks.values() if not f)
        if self._missing_n < GONE_MASS:
            needs.solved(self, "missing")
        self._superseded_n = 0
        self._gone_due: list = []
        self._gone_overdue = 0
        tracked = {str(r["id"]) for r in rows}
        for row in rows:
            if row["state"] != "offloaded" or row["id"] in self.promote_running or _unlinked(row):
                continue
            if row["id"] in detached:
                continue  # L was taken away for an arr import (`_arr_imports` puts it back or lets go)
            found = disks.get(row["id"])
            if found is None:
                found = self._find_disk(row)
            if not found:  # L is gone from every disk: alert, never fail the row for it
                if unknown:
                    continue
                if self._l_gone(db, row, now, budget):
                    budget[0] -= 1
                continue
            self._gone_clear(db, row["id"])
            if len(found) > 1:
                self._log_skip(row, found)
                continue
            disk = found[0]
            ext = os.path.splitext(row.get("lib_path") or "")[1]
            try:
                got = os.readlink(disk)
            except (OSError, TypeError):
                got = None
            if got is None and (not os.path.lexists(disk) or os.path.islink(disk)):
                # L went since it was listed above (an arr rename, the mover; the lookups for
                # other rows take a while), or is a link that cannot be read now: not replaced.
                # The next pass judges it (gone or moved); only a real file at L fails the row
                continue
            # by name, as ops does: a mount spelled another way still counts
            if got is not None and os.path.basename(got) == f"{row['id']}{ext}":
                continue
            other = os.path.splitext(os.path.basename(got))[0] if got is not None else ""
            if other and other != str(row["id"]) and other in tracked:
                # another tracked row's tierfs link (an arr rename shuffle, a name swap): not
                # new media at L. Failing the row as replaced would let the orphan cleanup free
                # the stub that this row's own link, now at another path, still serves.
                self._once("l_shuffle", row["id"], other=other)
                continue
            if got is None:
                # only a thing at L that is not a link is "replaced". A link that could not be read, or
                # an L that went away after `disks` was built (a disk dropping mid-pass, an arr at a
                # rename), is not judged: a failed row errors its players, a gone L goes to `_l_gone`
                try:
                    if stat_mod.S_ISLNK(os.lstat(disk).st_mode):
                        continue
                except OSError:
                    continue
            near = self._own_link_near(row, ext)
            if near:
                # the row's own link sits under another name in L's folder (a rename moved it and put
                # another file at its old name): the stub still serves it, so this is not "L replaced"
                # (the orphan cleanup would free that stub). lib_path follows the link, else someone looks.
                if not self._l_moved(db, row, {"paths": [near]}):
                    self._once("l_shuffle", row["id"])
                continue
            if not self.cfg.apply:
                log.warning("dry run: would mark %s failed, L replaced (%s)", row["id"], disk)
                continue
            if self.state.update_if(db, row["id"], "offloaded", state="failed",
                                    restore_note="L replaced"):
                self.state.log_event(db, row["id"], "l_replaced", {"lib_path": row.get("lib_path")})
                log.warning("%s: L replaced, no longer managed", row["id"])
        self._gone_finish(db, now)
        live = {r["id"] for r in rows if r["state"] == "offloaded"}
        for id in [i for i in self._gone_load(db) if i not in live]:
            self._gone_clear(db, id)  # the row moved on (promoted, failed, gone): no mark

    # ---- orphan stub cleanup

    def _orphan_note(self, id, what, msg, *a):
        """Log one line per (id, what), not once per pass."""
        if (id, what) not in self.orphan_logged:
            self.orphan_logged.add((id, what))
            log.warning("orphan %s: " + msg, id, *a)

    def _orphan_l_is_ours(self, row, ext) -> bool:
        """Something at L, on any disk, is a symlink into tierfs for this id (by name, as
        reconcile does). With no lib_path we cannot tell, so it counts as ours: keep."""
        if not row.get("lib_path"):
            return True
        for disk in self._find_disk(row):
            try:
                got = os.readlink(disk)
            except OSError:
                continue  # not a symlink (a regular file, or gone)
            if os.path.basename(got) == f"{row['id']}{ext}":
                return True
        return self._own_link_near(row, ext) is not None

    def _own_link_near(self, row, ext):
        """The share path of a symlink into tierfs for this id (by name, as reconcile does) under
        another name in L's folder, on any disk; else None. A rename that moved the row's link and
        put another file at its old name leaves this: the stub is still what that link plays."""
        lib, want = row.get("lib_path") or "", f"{row['id']}{ext}"
        for disk in self._disk_candidates(row):
            folder = os.path.dirname(disk)
            try:
                names = os.listdir(folder)
            except OSError:
                continue
            for n in names:
                try:
                    if n != os.path.basename(disk) and os.path.basename(os.readlink(os.path.join(folder, n))) == want:
                        return os.path.join(os.path.dirname(lib), n)
                except OSError:
                    continue  # not a symlink
        return None

    def _dead_successor_ok(self, db, row):
        """None when the row's lib_path is not a retired one (substitute.py renames the old row's
        lib_path to '<dir>/.dead-<id>-<name>' and points L at the replacing row). Else True when the
        replacing row (replaced_by of its release_dead event) is there and serves L: a tierfs link for
        its id, or a regular non-empty file (it was promoted since)."""
        from . import substitute as sub
        if db is None or not os.path.basename(row.get("lib_path") or "").startswith(sub.DEAD_PREFIX):
            return None
        nid = None
        try:
            for ev in reversed(self.state.events(db, row["id"])):
                if ev.get("kind") == "release_dead" and isinstance(ev.get("detail"), dict):
                    nid = ev["detail"].get("replaced_by")
                    break
        except Exception:  # noqa: BLE001
            return False
        nrow = self.state.get(db, nid) if nid else None
        if nrow is None or not nrow.get("lib_path") or nrow["state"] == "failed":
            return False
        for disk in self._find_disk(nrow):
            try:
                ls = os.lstat(disk)
            except OSError:
                continue
            if stat_mod.S_ISLNK(ls.st_mode):
                try:
                    ext = os.path.splitext(nrow.get("lib_path") or "")[1]
                    if os.path.basename(os.readlink(disk)) == f"{nid}{ext}":
                        return True
                except OSError:
                    continue
            elif stat_mod.S_ISREG(ls.st_mode) and ls.st_size > 0:
                return True
        return False

    def _superseded_by(self, db, row):
        """None when the row was not retired as an arr upgrade at another name (no l_superseded
        event). Else True when the upgrade's file (the event's path) is a complete local file on
        some disk, or the event predates the recorded path (the retire checked it then)."""
        if db is None:
            return None
        try:
            evs = [e for e in self.state.events(db, row["id"]) if e.get("kind") == "l_superseded"]
        except Exception:  # noqa: BLE001
            return None
        if not evs:
            return None
        detail = evs[-1].get("detail") if isinstance(evs[-1].get("detail"), dict) else {}
        path = detail.get("path")
        if not path:
            return True
        for disk in self._find_disk({"lib_path": path}):
            try:
                ls = os.lstat(disk)
            except OSError:
                continue
            if stat_mod.S_ISREG(ls.st_mode) and ls.st_size > 0:
                return True
        return False

    def _orphan_l_complete(self, row, db=None) -> bool:
        """A regular, non-empty file sits at L on some disk. The stub (the whole file after
        a promote takeover) and the manifest are all that is left of the exact copy, so
        they go only when something real has taken L's place: not when L is missing, empty
        or a symlink that is not ours. A row a substitute retired has no L of its own: its
        replacing row must serve the library path. A row the arr deleted (GONE_NOTE) has no L
        by design; the arr is asked again before its stub goes. A row the arr upgraded to a
        file at another name counts when that file is still a complete local file."""
        dead = self._dead_successor_ok(db, row)
        if dead is not None:
            return dead
        if row.get("restore_note") == GONE_NOTE:
            return True  # _orphan_one asks the arr again (_orphan_gone_confirmed) before removing
        sup = self._superseded_by(db, row)
        if sup is not None:
            return sup
        for disk in self._find_disk(row):
            try:
                ls = os.lstat(disk)
            except OSError:
                continue
            if stat_mod.S_ISREG(ls.st_mode) and ls.st_size > 0:
                return True
        if str(row.get("restore_note") or "").startswith("restored from the restore path"):
            # a restored row: the restore path's release took L's place, maybe under another name
            # in the same folder; a complete media file with L's stem there counts
            from .altmount import MEDIA_EXTS  # what the restore path picks its file by
            stem, lext = os.path.splitext(os.path.basename(row.get("lib_path") or ""))
            media = MEDIA_EXTS + ((lext.lower(),) if lext else ())  # a sidecar or a leftover is not media
            for disk in self._find_disk(row) or [d for d in self._disk_candidates(row)]:
                folder = os.path.dirname(disk)
                try:
                    names = os.listdir(folder)
                except OSError:
                    continue
                for n in names:
                    if not stem or not n.startswith(stem) or not n.lower().endswith(media):
                        continue
                    try:
                        ls = os.lstat(os.path.join(folder, n))
                    except OSError:
                        continue
                    if stat_mod.S_ISREG(ls.st_mode) and ls.st_size > 0:
                        return True
        return False

    def _orphan_stub(self, row, ext):
        """(stub, lstat, None) when the row's stub is exactly <root>/<id><ext>, a regular
        file with one link, directly in a stub root; (stub, None, None) when it is gone (a cleanup
        stopped after its unlink); else (None, None, why)."""
        id = str(row["id"])
        stub = row.get("stub_path") or ""
        if not stub or "/" in id or id in ("", ".", ".."):
            return None, None, "no usable stub_path or id"
        roots = [os.path.normpath(r.strip()) for r in self.cfg.stub_roots.split(",") if r.strip()]
        for root in roots:
            if stub != os.path.join(root, f"{id}{ext}"):
                continue
            try:
                ls = os.lstat(stub)
            except FileNotFoundError:
                with contextlib.suppress(OSError), os.scandir(root) as d:
                    if next(d, None) is not None:
                        return stub, None, None
                return None, None, "the stub root is empty or not there"  # a disk not mounted
            except OSError:
                return None, None, "the stub cannot be read"
            if not stat_mod.S_ISREG(ls.st_mode):
                return None, None, "the stub is not a regular file"
            if ls.st_nlink != 1:
                return None, None, f"the stub has {ls.st_nlink} links"
            return stub, ls, None
        return None, None, "the stub is not <stub root>/<id><ext>"

    def _orphans(self, db, rows, now):
        """Remove the stub and manifest of rows an arr upgrade or delete left behind
        (state=failed, restore_note "L replaced") once TIERING_ORPHAN_GRACE_DAYS have
        passed since the row was marked (its updated_ts). Every check must hold, else
        everything stays. Never touches L or the library. Dry run: logs only."""
        grace = self.cfg.orphan_grace_days
        if grace <= 0 or not self.cfg.manifests:
            return
        n = freed = 0
        self._orphan_budget = [GONE_LOOKUPS_PER_PASS]
        for row in rows:
            if row["state"] != "failed" or row.get("restore_note") not in ORPHAN_NOTES:
                continue
            marked = row.get("updated_ts")
            if not marked or now - float(marked) < grace * DAY:
                continue
            try:
                size = self._orphan_one(db, row)
            except Exception as e:
                log.error("orphan %s: cleanup failed: %s", row.get("id"), type(e).__name__)
                continue
            if size is not None:
                n += 1
                freed += size
        if n and self.cfg.apply:
            self._alert("orphan_stubs_removed", "orphans", count=n, bytes_freed=freed)

    def _still_gone(self, row) -> bool:
        """The arr is asked again before a deleted title's stub goes: no file, no queue entry, no
        path. An arr that does not answer, or none set, says "not sure" (False)."""
        arrs = self._arrs()
        if arrs is None or not hasattr(arrs, "locate"):
            return False
        try:
            loc = arrs.locate(row)
        except Exception:  # noqa: BLE001
            return False
        return loc is not None and not loc["paths"] and not loc["has_file"] and not loc["queued"]

    def _orphan_gone_confirmed(self, id, row) -> bool:
        """`_still_gone`, paced like the hourly lookups: a "no" is not asked again for
        GONE_LOOKUP_EVERY, and one pass asks for at most GONE_LOOKUPS_PER_PASS rows."""
        now = self.clock()
        if now < self.orphan_ask_next.get(id, 0.0):
            return False
        left = getattr(self, "_orphan_budget", None)
        if left is not None:
            if left[0] <= 0:
                return False
            left[0] -= 1
        if self._still_gone(row):
            return True
        self.orphan_ask_next[id] = now + GONE_LOOKUP_EVERY
        return False

    def _orphan_nzbs(self, db, row):
        """Remove the row's archived NZBs (nzb_path, nzb_path2, twin_nzb_path and those its backup list
        names, whose record goes with them): only regular files directly in the NZB archive, and never
        one another row or another record still names."""
        nzb_dir = self.cfg.nzb_dir or os.path.join(os.path.dirname(os.path.abspath(self.cfg.db)), "nzb")
        nzb_dir = os.path.normpath(nzb_dir)
        cols = ("nzb_path", "nzb_path2", "twin_nzb_path", "twin2_nzb_path")
        from . import newznab, substitute as sub
        id, kv = str(row.get("id")), getattr(self.state, "kv_list", None)
        mine, named = [row.get(c) for c in cols if row.get(c)], ""
        if kv:
            try:
                mine += backups.all_paths(db, row, self.state)
                # a file any other record names stays: a backup list, a swap's journal, a slow upgrade. Not the
                # row's own lists, nor the undo of its own swap, which went with the stub
                named = json.dumps([v for k, v in kv(db, "").items()
                                    if k not in (backups.KEY + id, f"{sub.BAD_KEY}:{id}")
                                    and not (k.startswith(sub.UNDO_KEY + ":") and isinstance(v, dict) and v.get("old") == id)],
                                   ensure_ascii=False)
            except Exception as e:  # noqa: BLE001  # who names what cannot be read: nothing is removed
                log.error("orphan %s: cannot read the records: %s", id, type(e).__name__)
                return
        others = set()
        for r in self.state.list_files(db) if mine else ():
            if r.get("id") != row.get("id"):
                others.update(os.path.normpath(r[c]) for c in cols if r.get(c))
        for p in mine:
            p = os.path.normpath(p)
            # (by name: an archive's name carries the hash of its content)
            if os.path.dirname(p) != nzb_dir or p in others \
                    or json.dumps(os.path.basename(p), ensure_ascii=False)[1:-1] in named:
                continue
            with newznab.ARCHIVE_LOCK:  # archive_nzb hands out existing (content-addressed) paths
                if newznab.archived_recently(p):
                    continue  # a qualify just got this path: its row is about to name it
                try:
                    if stat_mod.S_ISREG(os.lstat(p).st_mode):
                        os.unlink(p)
                except FileNotFoundError:
                    pass
                except OSError as e:
                    log.error("orphan %s: cannot remove an NZB: %s", row.get("id"), type(e).__name__)
        if kv:
            try:
                backups.forget(db, id, self.state)
            except Exception as e:  # noqa: BLE001
                log.error("orphan %s: cannot drop the backup list: %s", id, type(e).__name__)

    def _orphan_one(self, db, row):
        """Clean one row; returns the stub's size in bytes if it was (or, in a dry run,
        would be) removed, else None."""
        id = str(row["id"])
        ext = os.path.splitext(row.get("lib_path") or "")[1]
        if not row.get("stub_path") and row.get("restore_note") == RESTORED_NOTE \
                and os.path.basename(row.get("lib_path") or "").startswith(".dead-"):
            # an undone substitute that had been promoted: no stub or manifest, only its dead
            # name and archived NZBs (the original's row and hold are not touched)
            if self.deps.swap_original is None or self.deps.swap_original(db, id):
                self._orphan_note(id, "keep", "kept: a swap's original, its undo can still bring it back")
                return None  # a local original's row looks the same (failed, restored, .dead-) while its hold waits
            if not self.cfg.apply:
                self._orphan_note(id, "dry", "dry run: would clear the undone promoted row")
                return 0
            self._orphan_nzbs(db, row)
            cols = set(getattr(self.state, "COLUMNS", None) or FALLBACK_COLUMNS)
            drop = {k: None for k in ("nzb_path", "nzb_path2", "twin_nzb_path", "twin2_nzb_path") if k in cols}
            self.state.update_if(db, id, "failed", restore_note="orphan cleaned", lib_path=None, **drop)
            self.state.log_event(db, id, "orphan_stub_removed", {"id": id, "size": 0})
            return 0
        stub, ls, why = self._orphan_stub(row, ext)
        if stub is None:
            self._orphan_note(id, "keep", "kept: %s", why)
            return None
        mfiles = [os.path.join(self.cfg.manifests, f"{id}{x}") for x in (".json", ".chunks", ".fill")]
        mfiles += [subkeep.path_for(stub, id), subkeep.path_for(stub, id) + ".tmp", subkeep.ahash_path(stub, id), subkeep.ahash_path(stub, id) + ".tmp",
                   subkeep.hdrm_path(stub, id), subkeep.hdrm_path(stub, id) + ".tmp",
                   stitch.cues_path(stub), stitch.cues_path(stub) + ".tmp"]
        try:
            with open(mfiles[0]) as fh:
                man = json.load(fh)
            if not isinstance(man, dict) or man.get("stub_path") != stub:
                raise ValueError
        except (OSError, ValueError) as e:
            if ls is not None or not isinstance(e, FileNotFoundError):  # it goes right after the stub
                self._orphan_note(id, "keep", "kept: the manifest is missing or its stub_path differs")
                return None
        if self._orphan_l_is_ours(row, ext):
            self._orphan_note(id, "keep", "kept: L is (or may be) a tierfs symlink for this id")
            return None
        if not self._orphan_l_complete(row, db):
            self._orphan_note(id, "keep", "kept: no complete file at L")
            self._once("orphan_l_incomplete", id)
            return None
        if self.deps.original_held is not None and self.deps.original_held(db, id):
            self._orphan_note(id, "keep", "kept: the substitute that replaced it is not proven yet")
            return None
        if row.get("restore_note") == GONE_NOTE and not self._real_file_at(row.get("lib_path") or ""):
            # (a real file at L that is not ours is the title downloaded again: "L replaced")
            if not self._orphan_gone_confirmed(id, row):
                self._orphan_note(id, "keep", "kept: the arr did not confirm the item has no file")
                return None
        if self.deps.open_holders is None:
            self._orphan_note(id, "keep", "kept: no open-file check available")
            return None
        size = ls.st_size if ls is not None else 0
        if not self.cfg.apply:
            self._orphan_note(id, "dry", "dry run: would remove stub %s (%d bytes) and manifest",
                              stub, size)
            return size
        try:
            holders = self.deps.open_holders(stub) if ls is not None else []
        except Exception as e:
            holders = [-1]
            log.error("orphan %s: open check failed: %s", id, type(e).__name__)
        if holders:
            self._orphan_note(id, "keep", "kept: the open-file check is not clear")
            return None
        # right before deleting: the row and L again, and the stub is still the same file
        cur = self.state.get(db, id)
        if not cur or cur.get("state") != "failed" or cur.get("restore_note") not in ORPHAN_NOTES \
                or cur.get("stub_path") != stub or self._orphan_l_is_ours(cur, ext) \
                or not self._orphan_l_complete(cur, db):
            self._orphan_note(id, "keep", "kept: the row or L changed during the check")
            return None
        try:
            if ls is not None:
                now_ls = os.lstat(stub)
                if (now_ls.st_ino, now_ls.st_dev) != (ls.st_ino, ls.st_dev) or now_ls.st_nlink != 1:
                    raise OSError
                os.unlink(stub)
            elif os.path.lexists(stub):
                raise OSError
        except OSError:
            self._orphan_note(id, "keep", "kept: the stub changed or cannot be removed")
            return None
        for m in mfiles:
            try:
                os.unlink(m)
            except FileNotFoundError:
                pass
            except OSError as e:
                log.error("orphan %s: cannot remove %s: %s", id, os.path.basename(m),
                          type(e).__name__)
        from . import livestitch
        livestitch.drop(stub, id)  # a rebuild killed half way leaves gigabytes, now on the state SSD
        self._orphan_nzbs(db, row)
        # the path belongs to the file at L now (restored, or an arr's upgrade): register may take it
        cols = set(getattr(self.state, "COLUMNS", None) or FALLBACK_COLUMNS)
        drop = {k: None for k in ("nzb_path", "nzb_path2", "twin_nzb_path", "twin2_nzb_path") if k in cols}
        self.state.update_if(db, id, "failed", restore_note="orphan cleaned", lib_path=None, **drop)
        self.state.log_event(db, id, "orphan_stub_removed", {"id": id, "size": size})
        log.warning("orphan %s: stub and manifest removed (%d bytes)", id, size)
        return size

    # ---- the marker that ends a player's wait

    @staticmethod
    def _unservable(row):
        """True: no promote will fill this row's stub (a failed row: failed by hand, lost,
        unobtainable on every copy, restored or replaced), so a player waiting on a chunk
        that is not on disk must get an error now, as for a missing local file. False: a
        promote can still fill it. None: the row has no stub a player waits on."""
        if row is None:
            return None
        if row["state"] == "failed":
            return True
        if row["state"] in ("offloaded", "promoting"):
            return False
        return None

    def _on_its_way(self, id, mine=False):
        """A promote, demote or live switch is at work on `id`: its players keep waiting and
        the marker is left as it is. `mine`: the caller is that promote."""
        with self.mu:
            return ((id in self.promote_running and not mine) or id in self.demote_running
                    or self.grabbing.get(id, 0) > 0)

    def _fill_marker(self, db, row, mine=False):
        """Bring the row's `failed` fill line in step with `_unservable` (ops.sync_fill_failed):
        written for a failed row, so tierfs ends its players' waits at once; taken out for a row
        that can be fetched again. Skipped while the row is on its way. The fill file's stat is
        remembered, so a row nothing changed on costs one stat a pass. Never raises."""
        fm = self.deps.fill_marker
        if fm is None or not self.cfg.apply or not self.cfg.manifests or row is None:
            return ""
        id = row["id"]
        terminal = self._unservable(row)
        if terminal is None or self._on_its_way(id, mine):
            return ""
        fpath = os.path.join(self.cfg.manifests, f"{id}.fill")
        if self.marker_seen.get(id) == (terminal, _stat_key(fpath)):
            return ""
        if terminal and row.get("restore_note") == RESTORED_NOTE and self._stub_open(row):
            return ""  # restored from another release: a reader still on the old stub is not sent an error
        moving = []

        def recheck():  # under the id lock: the row and the runner must still say the same
            cur = self.state.get(db, id)
            if self._on_its_way(id, mine):
                moving.append(True)
                return None
            return self._unservable(cur)
        try:
            res = fm(db, id, terminal, self.want_off.get(id) or 0, recheck)
        except Exception as e:
            log.error("fill marker %s: %s: %s", id, type(e).__name__, e)
            return ""
        if res == "marked":
            log.warning("%s is %s: nothing will fetch it, so tierfs ends its players' waits now",
                        id, row.get("restore_note") or row["state"])
        elif res == "cleared":
            log.info("%s can be fetched again: tierfs's players wait for its promote", id)
        if res not in ("busy", "grab") and not moving:
            self.marker_seen[id] = (terminal, _stat_key(fpath))
        return res

    def _stub_open(self, row) -> bool:
        """Something (a tierfs reader included) has the row's stub open. Not sure counts as open;
        no check available, or no stub, counts as not."""
        p = row.get("stub_path")
        if not p or self.deps.open_holders is None:
            return False
        try:
            return bool(self.deps.open_holders(p))
        except Exception:  # noqa: BLE001
            return True

    def _sync_markers(self, db, rows):
        """Each pass: every failed, offloaded or promoting row's marker, so a row failed or put
        back by any path (another process, a restart) is in step within a pass."""
        for r in rows:
            if r.get("state") in ("failed", "offloaded", "promoting"):
                self._fill_marker(db, r)

    def _mark_check(self, id):
        """A player still waits on `id` inside the want spacing: if nothing will fetch the
        row, end its wait now instead of at the next pass."""
        try:
            db = self._open()
            self._fill_marker(db, self.state.get(db, id))
        except Exception as e:
            log.error("marker check %s: %s: %s", id, type(e).__name__, e)

    def _hold(self, id):
        with self.mu:
            self.grabbing[id] = self.grabbing.get(id, 0) + 1

    def _release(self, id, mine=False):
        """End one `_hold`; after the last, the marker is brought in step with what the
        switch left (a row still failed gets it, so a reader it did not move stops waiting)."""
        with self.mu:
            n = self.grabbing.get(id, 0) - 1
            if n > 0:
                self.grabbing[id] = n
            else:
                self.grabbing.pop(id, None)
        if n > 0 or self.deps.fill_marker is None or not self.cfg.apply:
            return
        try:
            db = self._open()
            self._fill_marker(db, self.state.get(db, id), mine=mine)
        except Exception as e:
            log.error("fill marker %s after its switch: %s: %s", id, type(e).__name__, e)

    @contextlib.contextmanager
    def _grab(self, db, id, mine=False):
        """Around a live switch of `id`: it may still move the row's players onto another
        file, so they keep waiting on the stub and no marker is written meanwhile, by this
        runner (`grabbing`) or another process (`deps.grab`, the flock ops.grab_running
        checks). `mine`: the switch runs inside the promote of `id`."""
        self._hold(id)
        try:
            if self.cfg.apply and self.deps.grab is not None:
                with self.deps.grab(db, id):
                    yield
            else:
                yield
        finally:
            self._release(id, mine)

    # ---- restore path

    def _auto_switch(self, id, why, from_promote=False):
        """An unrepairable chunk (every copy failed): when a Plex session plays the row and it has
        a restore-path release, move the viewers onto it (switch_live). Returns the outcome
        (switched, no_player_control, no_restore_path, mapping_failed, dry_run) or None when
        nothing was decided (off, no session, busy, row not switchable). Never raises. One switch
        per id at a time; a row with a running demote, or a promote other than the one
        that is calling (`from_promote`), is left alone. TIERING_APPLY
        unset: logs what it would do and changes nothing."""
        res = self._switch(id, why, from_promote=from_promote)
        if res and res["outcome"] is None and str(res.get("detail", "")).startswith("no session"):
            return "no_session"  # Plex was asked and nobody plays the row (the only "nobody" answer)
        return res["outcome"] if res else None

    def _switch(self, id, why, from_promote=False, by_hand=False, plex=None, **more):
        """The one live-switch path: the automatic trigger (`_auto_switch`) and `--switch-live`
        by hand (`switch_main`, `by_hand`) both end here, so both use the substitute (the
        planned alternative, else a live search), write the same `auto_switch` event and send
        the owner the same alerts. By hand the TIERING_AUTO_SWITCH switch and the once-only
        dry-run note do not apply. Returns `switch_live.auto_switch`'s result, or None when
        nothing was decided before it was asked (off, busy, row not switchable, a fault)."""
        if (self.deps.substitute if by_hand else None) is None and self.deps.restore is None:
            return None
        if not by_hand and not self.cfg.auto_switch:
            return None
        if not by_hand and not self.cfg.apply and id in self.dry_switched:
            return None  # the dry-run decision for this row was logged already
        from . import switch_live
        with self.mu:
            if id in self.switching or id in self.demote_running \
                    or (id in self.promote_running and not from_promote):
                return None
            self.switching.add(id)
        try:
            db = self._open()
            row = self.state.get(db, id)
            if row is None or row["state"] not in ("offloaded", "failed"):
                return None
            plex = plex or (self.deps.switch_plex() if self.deps.switch_plex
                            else switch_live.Plex())
            kw = {"path_map": self.cfg.path_map, "tierfs_mount": self.cfg.tierfs_mount,
                  "server_url": os.environ.get("TIERING_PLEX_PLAYER_URL") or None}
            if self.deps.switch_mapper:
                kw["mapper"] = self.deps.switch_mapper
            kw.update(more)
            sub = self.deps.substitute
            with self._grab(db, id, mine=from_promote):
                res = switch_live.auto_switch(db, row, plex, apply=self.cfg.apply,
                                              restore=sub or self.deps.restore, search=bool(sub),
                                              **kw)
        except switch_live.PlexRCError as e:
            log.warning("auto switch %s: %s", id, e)
            return None
        except Exception as e:
            log.error("auto switch %s raised %s: %s", id, type(e).__name__, e)
            return None
        finally:
            with self.mu:
                self.switching.discard(id)
        out = res["outcome"]
        if out == "dry_run":
            self.dry_switched.add(id)
        if out in ("no_player_control", "no_restore_path", "mapping_failed", "unconfirmed"):
            self._once(f"auto_switch_{out}", id, why=why, reason=res["detail"][:200])
        elif out == "switched":
            took = {k: res[k] for k in ("took_s",) if k in res}
            self._alert("auto_switch", id, why=why, outcome=out, **took)
            if res.get("unconfirmed"):
                self._alert("auto_switch_unconfirmed", id, why=why, unconfirmed=res["unconfirmed"])
            if id in self.flagged:
                self.flagged.discard(id)
                self._kv_set(self._open(), "flagged", sorted(self.flagged))
        return res

    def _replace_on(self) -> bool:
        return bool(self.cfg.auto_replace and self.cfg.apply and self.deps.substitute is not None)

    def _replace_due(self, db, id) -> bool:
        nxt = (self._kv_get(db, "replace_next", {}) or {}).get(str(id))
        return nxt is None or self.clock() >= float(nxt)

    def _plex_idle(self, row) -> bool:
        """True only when Plex was asked and no session plays the row's file. A Plex that is not
        set up, busy or unreadable is not "nobody": a replace never runs on a guess."""
        try:
            from . import switch_live
            plex = self.deps.switch_plex() if self.deps.switch_plex else switch_live.Plex()
            return not switch_live.find_sessions(plex, row.get("lib_path"))
        except Exception as e:  # noqa: BLE001
            log.info("replace %s waits: plex not answered (%s)", row.get("id"), type(e).__name__)
            return False

    def _replace_one(self, id, why, head_min_s=None) -> bool:
        """Background replace: find a release that qualifies (the same cut, the same
        resolution, sound and subtitles at least as good), verify it, and swap it in
        (`substitute`: for a dead remote with nobody watching, and for a local file the
        indexers have no exact NZB for). Plex is asked first (`_plex_idle`) and a local file
        must have no open reader before it is linked (substitute.LOCAL_OPEN: deferred, no try
        used); no other answer than "nobody plays it" starts a swap. Runs in its own thread. At most one try per
        REPLACE_COOLDOWN_S per row, kept in the db (marked before the try, so a crash
        in the middle cannot loop). True when the row was replaced; False means nothing
        changed and the caller falls back to what it did before this existed. Never raises."""
        if not self._replace_on():
            return False
        if _test_row(id) and not _test_route(id):  # also a row whose setup kept a hold copy, after its test removed its marks
            log.info("background replace %s skipped: a test row never takes a real release swap", id)
            return False
        for _ in range(240):  # a demote that is just ending (it found no exact NZB) holds the row
            if (id not in self.demote_running and id not in self.promote_running) \
                    or self.stop.is_set():
                break
            self.stop.wait(0.25)
        with self.mu:
            if id in self.replacing or id in self.switching or id in self.demote_running \
                    or id in self.promote_running:
                return False
            self.replacing.add(id)
        try:
            db = self._open()
            row = self.state.get(db, id)
            if row is None or row["state"] not in ("offloaded", "failed", "whole"):
                return False
            if row["state"] == "failed" and row.get("restore_note") == RESTORED_NOTE:
                return False  # already restored (a switch put the release in): nothing to replace
            if not self._replace_due(db, id):
                return False
            if not self._plex_idle(row):
                return False  # a viewer, or Plex not answering: nothing is swapped, no try is used
            now = self.clock()
            if row["state"] == "offloaded":
                if not self._stub_open(row):
                    self.open_since.pop(id, None)
                elif not self._open_idle(id, now):
                    # a download or a copy through the mount: the swap would end it. A failed row's reader
                    # is stuck already (the marker ends its wait), only the swap helps it, so that goes on
                    log.info("background replace %s deferred: a reader has the stub open", id)
                    return False
                else:
                    # the cap, not the entry's age: a want that comes now takes the entry away (_want)
                    log.info("background replace %s: the stub has been open %.0f min with nobody playing through it; "
                             "the swap goes on", id, STUB_OPEN_CAP_S / 60)
            def mark(cur):  # expired entries go, this id's cooldown starts
                nxt = {k: v for k, v in (cur or {}).items() if float(v) > now}
                nxt[str(id)] = now + REPLACE_COOLDOWN_S
                return nxt
            upd = getattr(self.state, "kv_update", None)
            if upd is not None and self.cfg.apply:
                upd(db, "replace_next", mark, {})  # atomic across threads and processes
            else:
                with self.mu:  # read, change, write under one lock: two ids never lose each other
                    self._kv_set(db, "replace_next", mark(self._kv_get(db, "replace_next", {})))
            log.warning("background replace %s (%s)", id, why)
            with self._grab(db, id):
                kw = {"plex_idle": lambda: self._plex_idle(row)} \
                    if _takes(self.deps.substitute, "plex_idle") else {}
                if head_min_s is not None and _takes(self.deps.substitute, "head_min_s"):
                    kw["head_min_s"] = head_min_s  # the head's play time for this swap (a page open's)
                res = self.deps.substitute(db, row, True, **kw)
        except Exception as e:  # noqa: BLE001
            log.error("background replace %s raised %s", id, type(e).__name__)
            self._once("background_replace_failed", id, why=why, reason=type(e).__name__)
            return False
        finally:
            with self.mu:
                self.replacing.discard(id)
        if res.ok:
            self._alert("background_replace", id, why=why)
            return True
        if res.reason in (LOCAL_OPEN, READS_SPENT, STOPPED):
            # a reader or viewer, the read cap, a stop: not a try and no alert; substitute keeps
            # the row alone for its deferral, then it is asked again
            self._replace_cooldown_clear(id)
            log.info("background replace %s deferred: %s", id, res.reason)
            return False
        log.info("background replace %s: %s", id, res.reason)
        self._once("background_replace_failed", id, why=why, reason=str(res.reason)[:200])
        return False

    def _format_pass(self, db):
        """A file new to the library in a format the rebuild gate refuses alerts once per format (fmtwatch)."""
        if not self.deps.rebuild_blockers or not hasattr(self.state, "list_files"):
            return
        try:
            fmtwatch.run(db, self.state, self.state.list_files(db),
                         lambda r: f[0] if len(f := self._find_disk(r)) == 1 else None,
                         lambda p: self.deps.rebuild_blockers(p, walk=False), self._alert, self.cfg.apply)
        except Exception as e:  # noqa: BLE001  # a watcher must never stop the pass
            log.warning("format watch failed: %s", type(e).__name__)

    def _plex_scan(self, db, rows, now, path_rks, by_rk_item):
        """plexscan.step: one forced credits/voice request at a time for a whole file whose Plex checks are open. Not
        while anybody watches, a mover runs or an offload is running; not for the never sections or an item with a
        second copy that is offloaded (it would collect the errors)."""
        if not self.plexdone or not self.cfg.apply:
            return
        state = {r["lib_path"]: r["state"] for r in rows}
        never = {s.lower() for s in self.cfg.hot.never_sections}

        def skip(r, rk):
            it = by_rk_item.get(rk) or {}
            return str(it.get("section") or "").strip().lower() in never or any(
                state.get(f, "whole") != "whole" for f in it.get("files") or [] if f != r["lib_path"])
        try:
            from . import plexscan
            plexscan.step(db, rows, self.plexdone, now,
                          lambda: not (plex_watch.sessions() or ops.mover_running() or self.demote_running),
                          lambda p: (sorted(path_rks.get(p) or [], key=lambda k: (len(k), k)) or [None])[0],
                          plex_watch.detect, plex_watch.has_intro, skip)
        except Exception as e:  # noqa: BLE001
            log.warning("plex scan step failed (%s)", type(e).__name__)

    def _stitched_pass(self, db, now):
        """Follow-up of a live-stitched promote (kv `stitched_pending`: id -> {was, since}). The
        file plays correctly but is a hybrid no release has the hash of, so a background replace
        swaps a qualifying whole release in: Plex idle, no open reader, one try per
        REPLACE_COOLDOWN_S (all in `_replace_one`). An entry goes when the row is replaced or
        gone, or its sha256 is back to `was`. When nothing qualifies the stitched file stays,
        one alert is raised, and the next try is after the cooldown. The exact original was
        already sought before the stitch (every copy and twin the promote could read)."""
        self._warm_sweep(db)
        pend = self._kv_get(db, "stitched_pending", {}) or {}
        self._plex_list(db, pend)
        self._prune_held(db)
        if not pend:
            return
        gone = []
        for id, ent in pend.items():
            row = self.state.get(db, id)
            # a promoting row still at `was` is a promote between queueing its follow-up and
            # keeping the stitched hash: the entry stays for it
            if row is None or row["state"] not in ("whole", "offloaded", "failed", "promoting") \
                    or (row.get("sha256") == ent.get("was") and row["state"] != "promoting"):
                gone.append(id)
        if gone:
            self._stitched_drop(db, gone)
        if not self._replace_on() or not self.cfg.apply:
            return
        for id in pend:
            with self.mu:
                if id in gone or id in self.stitching or id in self.replacing \
                        or id in self.promote_running or id in self.demote_running:
                    continue
                # a title in the hot set (played lately, in progress) would only be promoted
                # straight back: the entry stays pending until it leaves the set
                rk = (self.state.get(db, id) or {}).get("rating_key")
                if rk is not None and rk in self.desired_rks:
                    continue
                if not self._replace_due(db, id):
                    continue
                self.stitching.add(id)
            try:
                self._spawn(lambda id=id: self._stitched_one(id))
            except BaseException:  # no thread: the id would never be tried again
                with self.mu:
                    self.stitching.discard(id)
                raise

    def _plex_list(self, db, pend):
        """`plex-sps.list` beside the tierfs mount, for the Plex Transcoder wrapper (tiering/offload/plex-transcoder-wrap.sh),
        which keeps a GPU transcode's frames on the GPU unless its input is listed: the mount itself (an offloaded
        file may get a rebuilt stretch while it plays) and each whole file holding a rebuilt piece that kept no SPS
        of the original's (a GPU transcode stops at a new SPS). Plex maps that directory at the same path. Written
        only when it changes; never fails the pass."""
        if not self.cfg.tierfs_mount:
            return
        lines = ["prefix " + self.cfg.tierfs_mount.rstrip("/") + "/"]
        for id in sorted(pend):
            row = self.state.get(db, id)
            if not row or row["state"] != "whole" or not row.get("lib_path"):
                continue
            rep = []
            for e in self.state.events(db, id):  # oldest first: the latest stitch counts
                if e["kind"] == "stitched":
                    rep = (e.get("detail") or {}).get("report") or []
            if any(isinstance(p, dict) and p.get("sps_shared") is not True for p in rep) or not rep:
                lines.append("path " + row["lib_path"])
        text = "\n".join(lines) + "\n"
        path = os.path.join(os.path.dirname(self.cfg.tierfs_mount.rstrip("/")), "plex-sps.list")
        try:
            with open(path) as f:
                if f.read() == text:
                    return
        except OSError:
            pass
        try:
            with open(path + ".tmp", "w") as f:
                f.write(text)
            os.replace(path + ".tmp", path)
        except OSError as e:
            log.warning("plex-sps.list not written: %s", e)

    def _stitched_one(self, id):
        try:
            # nothing qualifying: _replace_one alerts once (background_replace_failed) and the
            # stitched file, which plays correctly, stays until the next try
            with self._repair_mu:
                done = self._repair_one(id)
            if done or self._replace_one(id, "stitched"):
                self._stitched_drop(self._open(), [id])
        except Exception as e:  # noqa: BLE001
            log.error("stitched follow-up %s raised %s", id, type(e).__name__)
        finally:
            with self.mu:
                self.stitching.discard(id)

    def _repair_one(self, id) -> bool:
        """A stitched row whose lost pieces the upload's PAR2 can rebuild gets the exact original back before any other
        release is looked for (repair.Hook.restore): the repaired file is built beside the library file and exchanged
        in under the checks of a release swap (Plex idle, no open reader, still the file the row describes); the
        stitched file stays in `<stub root>/<id>.held` for the grace days (repair.prune_held). Never while somebody
        plays it. True when the row's sha256 is the original's again. Never raises."""
        from . import livestitch
        from . import substitute as sub
        d = self.deps
        if not (self.cfg.apply and d.repair_exact and os.environ.get("TIERING_PAR2_REPAIR") != "0"
                and ops.exchange_available()) or _test_row(id):
            return False
        with self.mu:
            if id in self.replacing or id in self.switching or id in self.demote_running \
                    or id in self.promote_running:
                return False
            self.replacing.add(id)
        tmp = noted = None
        try:
            db = self._open()
            self._repair_hold_forget(db, id)  # what a stop between the record and the swap left
            row = self.state.get(db, id)
            was = ((self._kv_get(db, "stitched_pending", {}) or {}).get(str(id)) or {}).get("was")
            lib = self._resolve_disk(row) if row else None
            if lib:  # what a crash left (a whole file): nothing else sweeps this name
                try:
                    os.unlink(f"{lib}{ops.TMP_SUFFIX}-par2")
                except OSError:
                    pass
            if not (lib and was and row["state"] == "whole" and row.get("nzb_path") and row.get("sha256") != was
                    and self._plex_idle(row) and not self._local_open(lib)):
                return False
            ls = os.lstat(lib)
            if not stat_mod.S_ISREG(ls.st_mode) or ls.st_nlink != 1 or ls.st_size != row.get("size") \
                    or ls.st_mtime_ns != row.get("mtime_ns"):
                return False  # not the file the row describes: nothing is done
            root, why = ops._pick_stub_root(lib, None)
            held = os.path.join(root, f"{id}{sub.HOLD}") if root else None
            if not held or os.path.lexists(held) or shutil.disk_usage(os.path.dirname(lib)).free \
                    < ls.st_size + ops.RESTORE_SPACE_MARGIN:
                return False
            tmp = f"{lib}{ops.TMP_SUFFIX}-par2"
            # the newest stitch: the file before it had `was`, so only its stretches differ from it
            ev = ([e.get("detail") or {} for e in self.state.events(db, id) if e["kind"] == "stitched"] or [{}])[-1]
            ranges = list(ev.get("ranges") or []) if ev.get("was") == was else []
            if ranges:
                near = ev.get("patched")
                if near is None:  # an older event: the patches lie beside a stretch and in the cues at either end
                    m = 64 << 20
                    near = [[0, m], [ls.st_size - m, ls.st_size]] + [[a - m, z + m] for a, z in ranges]
                ranges = [(max(a, 0), min(z, ls.st_size)) for a, z in livestitch._merged([*ranges, *near])]
            with self._grab(db, id):
                got = d.repair_exact(db, row, lib, tmp, was, ranges)
                if got is None:
                    return False
                hook, stats = got
                # made like the old file: owner, mode, times (a library file is Plex's to read)
                if os.geteuid() == 0:
                    os.chown(tmp, ls.st_uid, ls.st_gid)
                os.chmod(tmp, stat_mod.S_IMODE(ls.st_mode))
                os.utime(tmp, ns=(ls.st_atime_ns, ls.st_mtime_ns))
                # the file may have been opened or played while it was built: asked again at the swap
                if not self._plex_idle(row) or self._local_open(lib) \
                        or (lambda n: (n.st_ino, n.st_size, n.st_mtime_ns))(os.lstat(lib)) \
                        != (ls.st_ino, ls.st_size, ls.st_mtime_ns):
                    log.info("repair %s deferred: the file is in use or changed", id)
                    return False
                # recorded before the swap: a stop right after it must leave a hold `prune_held` knows of.
                # A full-size file nobody removes at that name would refuse every later repair and swap.
                self.state.kv_update(db, "repair_held", lambda cur: {**(cur or {}), str(id): {
                    "held": held, "ino": ls.st_ino, "ts": self.clock()}}, {})
                noted = db
                ops._exchange(tmp, lib)
                if os.lstat(tmp).st_ino != ls.st_ino:  # not the file this repair was built from: put back
                    ops._exchange(tmp, lib)
                    return False
                os.rename(tmp, held)
                tmp = None
                ops._fsync_dir(os.path.dirname(lib))
                self.state.update_if(db, id, "whole", sha256=was)
                hook.repaired(stats.get("chunks", 0), stats)
                self.state.log_event(db, id, "stitched_repaired", {"bytes": stats["bytes"], "was": was})
            self._strike_repaired(db, id)
            return True
        except Exception as e:  # noqa: BLE001  # a failed repair is recorded by the Hook; the release swap goes on
            log.info("repair %s: %s", id, type(e).__name__ if not getattr(e, "reason", None) else e.reason)
            return False
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            if noted is not None:
                self._repair_hold_forget(noted, id)
            with self.mu:
                self.replacing.discard(id)

    def _repair_hold_forget(self, db, id):
        """Drop the kv `repair_held` record of a hold that was never made (the repair stopped before
        its swap): `prune_held` must not take a later file at that name for it. Never raises."""
        try:
            h = (self._kv_get(db, "repair_held", {}) or {}).get(str(id))
            if isinstance(h, dict) and not os.path.lexists(str(h.get("held") or "")):
                self.state.kv_update(db, "repair_held",
                                     lambda cur: {k: v for k, v in (cur or {}).items() if k != str(id)}, {})
        except Exception as e:  # noqa: BLE001
            log.warning("repair hold record of %s not dropped: %s", id, type(e).__name__)

    def _prune_held(self, db):
        """The stitched files a repair took out of the library go after the swap grace days."""
        try:
            from . import repair as par2_repair
            from . import substitute as sub
            par2_repair.prune_held(db, sub.hold_grace_days(), self.clock())
        except Exception as e:  # noqa: BLE001
            log.warning("repair holds not pruned: %s", type(e).__name__)

    def _local_open(self, path) -> bool:
        """Something has the file open, or that cannot be told. No check wired: nothing is asked."""
        if self.deps.open_holders is None:
            return False
        try:
            return bool(self.deps.open_holders(path))
        except Exception:  # noqa: BLE001
            return True

    def _stitched_drop(self, db, ids):
        drop = {str(i) for i in ids}
        self.state.kv_update(db, "stitched_pending",
                             lambda cur: {k: v for k, v in (cur or {}).items() if k not in drop}, {})

    def _replace_cooldown_clear(self, id):
        def drop(cur):
            return {k: v for k, v in (cur or {}).items() if k != str(id)}
        try:
            db = self._open()
            upd = getattr(self.state, "kv_update", None)
            if upd is not None and self.cfg.apply:
                upd(db, "replace_next", drop, {})
            else:
                with self.mu:
                    self._kv_set(db, "replace_next", drop(self._kv_get(db, "replace_next", {})))
        except Exception as e:  # noqa: BLE001
            log.error("replace cooldown clear %s raised %s", id, type(e).__name__)

    def _spawn_switch_or(self, id, why, otherwise, replace=True):
        """Run the automatic switch for `id` in its own thread (the pass must not wait for a
        restore). When Plex says nobody watches the row (`no_session`; with the switch off there
        is no check), try the background replace; when that does not replace it either, call
        `otherwise` (the plain auto restore, or None). Any other answer (a player that cannot be
        controlled, a mapping that failed, Plex busy or unreadable) may mean a viewer is
        playing: nothing is swapped under them. `replace=False`: the switch only."""
        switch_on = self.cfg.auto_switch and self.deps.restore is not None
        replace = replace and self._replace_on()
        if not switch_on and not replace:
            if otherwise:
                otherwise()
            return

        def run():
            try:
                # unconfirmed: the file was already restored and the player sent the switch
                out = self._auto_switch(id, why) if switch_on else None
                if replace and (out == "no_session" or not switch_on) \
                        and self._replace_one(id, why):
                    return
                if out not in ("switched", "unconfirmed") and otherwise:
                    otherwise()
            finally:
                self._release(id)
        self._hold(id)  # from now: a player waiting on the row waits for the switch, not a marker
        try:
            self._spawn(run)
        except BaseException:  # no thread: nothing would ever end the hold
            self._release(id)
            raise

    def _has_restore_path(self, db, id) -> bool:
        row = self.state.get(db, id)
        p = (row or {}).get("nzb_path2")
        return bool(p) and os.path.exists(p)

    def _lost_missing_l(self, db, rows):
        """A failed "lost" row whose L is gone from every disk has no file in the library. Its
        stub, manifest and NZBs are still here. It is handed to the re-download flow (it confirms the
        copy, restores from the restore path, or searches for a replacement; the arr has nothing to
        delete), and alerts once."""
        from . import redownload
        rd = self._redl
        if rd is None:
            return
        tracked = self._kv_get(db, "redownloads", {}) or {}
        for row in rows:
            id = row["id"]
            if (row["state"] != "failed" or not str(row.get("restore_note") or "").startswith("lost:")
                    or str(row.get("restore_note") or "") in redownload.TERMINAL_NOTES
                    or not row.get("lib_path") or self._find_disk(row) or id in self.promote_running):
                continue
            ent = tracked.get(id) or {}
            if ent and not ent.get("stalled"):
                continue  # a search is still running
            if not self._l_missing(row):
                continue
            self._once("lost_l_missing", id)
            try:
                rd.mark_lost(db, id, "l_missing", "L is gone from every disk")
            except Exception as e:  # noqa: BLE001
                log.error("re-download: marking %s failed: %s", id, type(e).__name__)

    def _auto_restore(self, id, why):
        """The exact copy is bad (bad_chunk, or a remote that is permanently short): first the
        background replace (a verified release swapped in with no local copy), and when that
        does not replace it, `_auto_restore_plain` for somebody who waits for a picture. With nobody there the lost
        flow swaps the row to its backup: the whole file is not fetched."""
        wanted = self._asked_for(id)  # asked before the replace, which may look for long

        def then(in_thread=False):
            if wanted:
                self._auto_restore_plain(id, why, in_thread)
            else:
                self._lost_after_failed_restore(id, why, "nobody waits for it")
        if not self._replace_on():
            return then()

        def run():
            if not self._replace_one(id, why):
                then(in_thread=True)
        self._spawn(run)

    def _auto_restore_plain(self, id, why, in_thread=False):
        """When TIERING_AUTO_RESTORE is on, bring the file back as the restore path's release, in
        its own thread. Once per id and process: a failed try is not repeated every pass."""
        if not self.cfg.auto_restore or id in self.restore_tried:
            return
        self.restore_tried.add(id)
        if not self.cfg.apply:
            log.error("dry run: would restore %s from the restore path (%s)", id, why)
            return
        if self.deps.restore is None:
            log.error("%s: TIERING_AUTO_RESTORE is on but this runner has no restore", id)
            return

        def run():
            with self.mu:
                if id in self.restore_running:
                    return  # a lost-flow restore of this id runs: one at a time
                self.restore_running.add(id)
            try:
                self._restore_one(id, why)
            finally:
                with self.mu:
                    self.restore_running.discard(id)
        if in_thread:
            run()
        else:
            self._spawn(run)

    def _restore_one(self, id, why, keep_name=True):
        try:
            db = self._open()
            row = self.state.get(db, id)
            if row is None:
                return None
            log.warning("restore %s from the restore path (%s)", id, why)
            # the restore moves the row's players onto the new file: until it ends they keep
            # waiting on the stub, and no `failed` marker is written (a switch does the same)
            with self._grab(db, id):
                res = self.deps.restore(db, row, True, keep_name,
                                        **({"stop": self.stop.is_set} if _takes(self.deps.restore, "stop") else {}))
        except Exception as e:
            log.error("restore %s raised %s: %s", id, type(e).__name__, e)
            self._alert("restore_failed", id, why=why, reason=f"{type(e).__name__}: {e}")
            self._lost_after_failed_restore(id, why)
            return None
        if res.ok:
            self._alert("restore_done", id, why=why)
        elif res.reason == STOPPED:  # the temp file stays; the lost flow (no alert) restores it again
            log.info("restore %s deferred: the runner is stopping", id)
            self._lost_after_failed_restore(id, why)
        else:
            self._alert("restore_failed", id, why=why, reason=res.reason)
            self._lost_after_failed_restore(id, why)
        return res

    def _lost_after_failed_restore(self, id, why, what="restore failed"):
        """A restore that failed leaves the row to the lost flow, which waits, confirms and finds
        another way back; it is never left untracked."""
        if why == "lost":
            return  # the lost flow itself ran it and notes the result
        try:
            rd = self.redownloader()
            if rd is None:
                return
            db = self._open()
            row = self.state.get(db, id)
            if row is not None and row["state"] in ("offloaded", "failed", "promoting"):
                rd.mark_lost(db, id, "a", f"{what} ({why})")
        except Exception as e:  # noqa: BLE001
            log.error("restore %s: marking lost failed: %s", id, type(e).__name__)

    def _once(self, kind, id, **detail):
        """Alert once per (kind, id), ever (the alerts file seeds this after a restart)."""
        if (kind, str(id)) in self.ops_alerted:
            return
        if not self.cfg.apply:
            log.error("dry run: %s on %s", kind, id)
            return
        self.ops_alerted.add((kind, str(id)))
        self._alert(kind, id, **detail)

    def _swaps(self):
        """Finish or undo a substitute swap a crash cut short, and carry Plex's watch state over
        to a swapped file. Both are no-ops with nothing journaled. One connection of their own
        per pass, closed after; a step that raised leaves no transaction open for the next."""
        if not self.cfg.apply:
            return
        fns = [(name, fn) for name, fn in (("swap_recover", self.deps.swap_recover),
                                           ("settle_plex", self.deps.settle_plex),
                                           ("settle_arr", getattr(self.deps, "settle_arr", None)))
               if fn is not None]
        if not fns:
            return
        try:
            db = self._open()
        except Exception as e:  # noqa: BLE001  # asked again at the next pass
            log.error("swap checks skipped: state db not opened (%s)", type(e).__name__)
            return
        try:
            for name, fn in fns:
                try:
                    res = fn(db)
                    if name == "swap_recover":
                        self._swap_stuck(res, db)
                except Exception as e:  # noqa: BLE001  # asked again at the next pass
                    log.error("%s raised %s", name, type(e).__name__)
                    with contextlib.suppress(Exception):
                        db.rollback()
        finally:
            with contextlib.suppress(Exception):
                db.close()

    def _swap_stuck(self, res, db=None):
        """A swap its journal can neither finish nor undo may leave L pointing at nothing a player
        can read, and every job that waits for an empty journal waits with it. Nobody was told:
        one alert per swap and spell, once it has lasted SWAP_STUCK_ALERT_S."""
        n = res.get("stuck") if isinstance(res, dict) else 0
        ids = res.get("ids") or [] if isinstance(res, dict) else []
        for key in [k for k in list(self.needs_open) if k.startswith("swap:") and k[5:] not in ids]:
            needs.solved(self, key)
        if not n:
            self.swap_stuck = None
            return
        from .substitute import UNDO_KEY
        now, before = self.clock(), self.swap_stuck or {}
        self.swap_stuck = {i: before.get(i, (now, False)) for i in ids or [None]}
        for i, (first, told) in list(self.swap_stuck.items()):
            if told or now - first < SWAP_STUCK_ALERT_S:
                continue
            self.swap_stuck[i] = (first, True)
            hours = round((now - first) / 3600, 1)
            if i is None:
                self._alert("swap_stuck", None, swaps=n, hours=hours)
                continue
            undo = self._kv_get(db, f"{UNDO_KEY}:{i}")  # without its record a swap cannot be undone: no button
            needs.need(self, "swap_stuck", i, f"swap:{i}", needs.title_of(self, i),
                       f"A file swap has been stuck for {hours} hours. The automation can neither finish nor undo it, and "
                       "tries again every minute. The usual cause is a library disk that is not mounted or a file that "
                       "was moved." + (" Undoing puts the old file back, if it is still kept." if undo else ""),
                       ("undo_swap", "leave") if undo else ("leave",), swaps=n, hours=hours)

    def _resume_hashes(self):
        """A substitute whose hash build a restart cut short, or that a by-hand switch left to
        the runner, has a `pending` manifest. Start the build, once per id per process (the
        build itself refuses a second run), and only for a row that is `offloaded`."""
        if not self.cfg.apply or not self.deps.hash_resume or not self.cfg.manifests:
            return
        try:
            names = sorted(os.listdir(self.cfg.manifests))
        except OSError:
            return
        # a manifest seen not pending is not opened again until it changes: this runs at every pass
        settled = self.__dict__.setdefault("hash_settled", {})
        for n in names:
            id = n[:-5]
            if not n.endswith(".json") or id in self.hash_resumed:
                continue
            if self.hash_retry_at.get(id, 0.0) > self.clock():
                continue  # a build that stopped waits out its back-off
            key = _stat_key(os.path.join(self.cfg.manifests, n))
            if key is None or settled.get(id) == key:
                continue
            try:
                with open(os.path.join(self.cfg.manifests, n)) as f:
                    man = json.load(f)
                pending = man.get("pending") is True
            except (OSError, ValueError, AttributeError):
                continue
            if not pending:
                settled[id] = key
                continue
            if man.get("born") is True:  # a whole read of its middle from usenet: only when asked for
                from . import substitute as sub
                if not sub.born_hash():
                    continue
            try:
                cur = self.state.get(self.db(), id)
            except Exception:  # noqa: BLE001  # asked again at the next pass
                continue
            if not cur or cur["state"] != "offloaded":
                continue  # retired by a later substitute, or failed: its file is not fetched
            if not cur.get("lib_path"):
                continue  # not linked yet: the local swap in progress owns its hash build
            if os.path.exists(os.path.join(self.cfg.manifests, f"{id}.fill")):
                continue  # a promote read its middle and could not settle it (UNDECIDED): the same read again tells no more
            self.hash_resumed.add(id)

            def run(id=id):
                try:
                    out = self.deps.hash_resume(self._open(), id)
                    if out is None:
                        # another process is building it (a by-hand switch), or the whole-file
                        # read counter is empty: look again later, not at every pass
                        self.hash_retry_at[id] = self.clock() + UNSURE_RETRY
                        self.hash_resumed.discard(id)
                    elif out is True:
                        self.hash_fails.pop(id, None)
                        self.hash_retry_at.pop(id, None)
                    else:
                        self._hash_stopped(id)
                except Exception as e:
                    log.error("hash resume %s raised %s", id, type(e).__name__)
                    self._hash_stopped(id)
            log.info("resuming the hash build of %s", id)
            try:
                self._spawn(run)
            except BaseException:  # no thread: "once per process" would mean never
                self.hash_resumed.discard(id)
                raise

    def _hash_stopped(self, id):
        """A hash build stopped (a read fault, a zero run): the manifest is still pending, so ask
        again after the same capped doubling delay promotes use, at most HASH_RETRY_MAX times
        per process. Every try reads the whole file from the remote, so the cap, not the
        delay, is what bounds the reads. After the cap it is alerted once and asked again
        every HASH_GAVE_UP_RETRY (the whole-file read budget still bounds the reads)."""
        with self.mu:
            n = self.hash_fails[id] = self.hash_fails.get(id, 0) + 1
            if n >= HASH_RETRY_MAX:
                # alerted once, but not abandoned: a pending row can neither be promoted nor
                # restored, so it is asked again, seldom (the whole-file read budget bounds it)
                self._once("substitute_hash_gave_up", id, failures=n)
                self.hash_retry_at[id] = self.clock() + HASH_GAVE_UP_RETRY
                self.hash_resumed.discard(id)
                return
            self.hash_retry_at[id] = self.clock() + min(RETRY_DELAY * 2 ** (n - 1), BACKOFF_MAX)
            self.hash_resumed.discard(id)

    def _hash_pending(self, id) -> bool:
        """A release that was never hashed (or whose hash build has not ended): its manifest says `pending`,
        so there is no chunk list and no sha256 yet."""
        if not self.cfg.manifests:
            return False
        try:
            with open(os.path.join(self.cfg.manifests, f"{id}.json")) as f:
                return json.load(f).get("pending") is True
        except (OSError, ValueError, AttributeError):
            return False

    def _follow_once(self):
        """Read new tierfs events. A `want` starts its promote now; the rest wait
        in tail_events for the next pass."""
        with self.follow_mu:
            for ev in self.scanner.scan():
                if ev["ev"] == "want":
                    self._want(ev)
                else:
                    self.tail_events.append(ev)

    def _want(self, ev):
        """A player waits on a file that is not all on local disk: promote it now,
        ahead of every other promote and outside the concurrency limit."""
        id = ev["id"]
        now = self.clock()
        if now - ev["ts"] > WANT_FRESH:  # nobody waits that long
            return
        off = ev.get("offset")
        with self.mu:
            self.asked[id] = now
            if not ev.get("page"):  # an opened play screen is no viewer yet: it holds nobody else's fetch up
                self.watched[id] = max(self.watched.get(id, 0.0), now)
                self.open_since.pop(id, None)  # a player read it: its open counts from here (_open_idle)
            if off is not None:
                self.want_off[id] = off
            # a player waits: the retry backoff does not apply, only the 60 s spacing
            if not self.cfg.apply or id in self.promote_running or id in self.demote_running:
                return
            if now - self.want_last.get(id, -WANT_SPACING) < WANT_SPACING:
                # no new attempt yet, but the row may have been failed since the last one
                if self.deps.fill_marker is None or now - self.want_checked.get(
                        id, -MARK_CHECK_SPACING) < MARK_CHECK_SPACING:
                    return
                self.want_checked[id] = now
                check = True
            else:
                check = False
                self.want_last[id] = now
                self.promote_running.add(id)
                self.promote_started[id] = now
        if check:
            self._spawn(lambda: self._mark_check(id))
            return
        try:
            self._spawn(lambda: self._want_worker(id))
        except BaseException:  # no thread: nothing would ever take the id out again
            with self.mu:
                self.promote_running.discard(id)
                self.promote_started.pop(id, None)
                self.want_last.pop(id, None)  # the player still waits: its next want tries at once
            raise

    def _asked_for(self, id) -> bool:
        """Somebody opened or played this file within the last hour, also when its promote has ended since."""
        return self.clock() - self.asked.get(id, -ASKED_TTL) < ASKED_TTL

    def _is_watched(self, id, now=None) -> bool:
        """Someone is watching this file (call with self.mu held or not: a dict read)."""
        t = self.watched.get(id)
        if t is not None and (now if now is not None else self.clock()) - t < WATCHED_TTL:
            return True
        return self._reader_open(id)

    def _reader_open(self, id) -> bool:
        """A reader (a download, a converted download, a copy: no Plex session, and no want while
        it stays behind the fill) still has the file open through tierfs, which holds the stub
        open for each reader handle. Only for a running promote; the scan is reused for
        READER_CHECK_TTL. Not sure counts as open. Never call with self.mu held."""
        stub = self.reader_stub.get(id)
        if not stub or self.deps.open_holders is None:
            return False
        now = self.clock()
        seen = self.reader_seen.get(id)
        if seen is not None and now - seen[0] < READER_CHECK_TTL:
            return seen[1]
        try:
            held = bool(self.deps.open_holders(stub))
        except Exception:  # noqa: BLE001
            held = True
        self.reader_seen[id] = (now, held)
        return held

    def _watched_running(self, but=None) -> bool:
        now = self.clock()
        with self.mu:
            running = [o for o in self.promote_running if o != but]
        return any(self._is_watched(o, now) for o in running)

    def _urgent(self, id):
        """A promote's `urgent`: a viewer waits, or a play-screen open gave it a head start, which gives way to real viewers."""
        if self._is_watched(id):
            return True
        return id in self.page_fix and (ops.GIVE_WAY if self._watched_running(but=id) or self._disk_played(id) else True)

    def _yield_to_watched(self, id=None):
        """Block while a promote someone is watching runs, unless `id` is watched too.
        Promotes nobody watches call it before each chunk, the demote worker before each file."""
        paused = False
        while not self.stop.is_set():
            if (id is not None and self._is_watched(id)) or not self._watched_running(but=id):
                break
            if not paused:
                paused = True
                log.info("%s paused: a watched file is being fetched",
                         f"promote {id}" if id is not None else "demotes")
            self.stop.wait(YIELD_POLL)
        if paused:
            log.info("%s resumed", f"promote {id}" if id is not None else "demotes")
        if self._disk_played(id):  # slowed, not held: a promote that waits for a whole film would hold the night's demotes too
            self.stop.wait(max(0.0, self.paced.get(id, 0.0) + ops.CHUNK / _HeldCopy.BPS - self.clock()))
            self.paced[id] = self.clock()

    def _dev(self, r):
        """The disk a row's file is on, None when unknown."""
        found = self._find_disk(r)
        try:
            return os.stat(found[0]).st_dev if len(found) == 1 else None
        except OSError:
            return None

    def _disk_played(self, id) -> bool:
        t, devs = self.played_devs
        dev = self.promote_dev.get(id)
        return dev is not None and dev in devs and self.clock() - t < WATCHED_TTL

    def _session_wants(self, sessions, rows_by_rk, now):
        """A live Plex session on a file that is not all on disk is a want: its promote
        starts now, outside the concurrency limit, and the others pause."""
        devs = set()
        for s_ in sessions:
            rk = s_.get("ratingKey")
            for r in rows_by_rk.get(str(rk), []) if rk is not None else []:
                devs.add(self._dev(r))
                if r["state"] in ("offloaded", "promoting"):
                    self._want({"id": r["id"], "ts": now})
        self.played_devs = (now, frozenset(devs))  # no session list: empty, the promotes go on as before

    def _want_worker(self, id):
        try:
            db = self._open()
            with self.mu:
                saved = {k: v for k, v in self.want_last.items() if self.clock() - v < DAY}
                self.want_last = dict(saved)
            self._kv_set(db, "want_last", saved)
            self._want_relocate(db, id)
            self._promote_one(db, id, None, wanted=True)
        except Exception as e:
            log.error("wanted promote %s died: %s: %s", id, type(e).__name__, e)
            with self.mu:
                self.promote_running.discard(id)
                self.page_fix.discard(id)
                self.promote_started.pop(id, None)

    def follow_forever(self):
        while not self.stop.is_set():
            try:
                self._follow_once()
            except Exception as e:
                log.error("event follower failed: %s", type(e).__name__)
            self.stop.wait(FOLLOW_POLL)

    def _bad_chunks(self, db, now):
        self.slot_timeouts = 0
        night = next_night_start(now, self.cfg.window)
        self.slot_alerted = {k for k in self.slot_alerted if k[0] == night}
        self._follow_once()
        with self.follow_mu:
            evs, self.tail_events = self.tail_events, []
        for ev in evs:
            if ev["ev"] == "slot_timeout":
                self.slot_timeouts += 1
                if (night, ev["id"]) in self.slot_alerted:
                    continue
                self.slot_alerted.add((night, ev["id"]))
                self._kv_set(db, "slot_alerted", sorted(self.slot_alerted))
                if not self.cfg.apply:
                    log.error("dry run: slot_timeout on %s", ev["id"])
                    continue
                self._alert("slot_timeout", ev["id"])
                continue
            self.pending_bad[ev["id"]] = ev
        for id, ev in list(self.pending_bad.items()):
            row = self.state.get(db, id)
            if row is None or row["state"] not in ("offloaded", "promoting", "offloading") \
                    or (not ev.get("held") and ev["ts"] <= (row.get("updated_ts") or 0)):
                del self.pending_bad[id]
                continue
            if id in self.promote_running:
                continue
            if id in self.demote_running:  # the demote's own writes would race ours
                ev["held"] = True  # and its later updated_ts must not drop this event
                continue
            if row["state"] == "offloading" and int(row.get("step") or 0) >= PUNCH_STEP \
                    and self.deps.recheck is not None and self.cfg.apply:
                # an offload stopped after its punch (a restart) and not yet resumed: the recheck
                # takes offloaded rows only and would drop this without a word. Kept until it ended.
                if not ev.get("held"):
                    log.warning("%s: bad chunk at offset %s in a stopped offload; kept until it ended",
                                id, ev.get("offset"))
                ev["held"] = True
                continue
            del self.pending_bad[id]
            if id in self.rechecking:  # its chunk is being read again: that read decides
                continue
            if row["state"] == "offloading" and int(row.get("step") or 0) < PUNCH_STEP:
                self._bad_before_punch(id, ev)
                continue
            if self.deps.recheck is not None and self.cfg.apply:
                # a passing fault (two failed reads) must not cost the exact release: read the
                # chunk again, after pauses, off the pass thread
                with self.mu:
                    self.rechecking.add(id)
                try:
                    self._spawn(lambda id=id, ev=ev: self._recheck_then_fail(id, ev))
                except BaseException:
                    # no thread: an id left "rechecking" drops every later bad chunk of its file.
                    # The event is kept for the next pass.
                    with self.mu:
                        self.rechecking.discard(id)
                    ev["held"] = True
                    self.pending_bad[id] = ev
                    raise
                continue
            self._fail_bad_chunk(db, id, row, ev, now)

    def _fail_bad_chunk(self, db, id, row, ev, now):
        """With TIERING_AUTO_RESTORE the row is failed and swapped for the restore path's
        release at once. Without it the row is not failed here: a bad read may be one bad copy
        only. A promote (first in line, whether or not the hot set wants the file) verifies
        every chunk and uses failover and the twin. Only a promote that ends `failed`
        (mismatch on every copy) makes the file lost (see `_after`)."""
        if self.cfg.auto_restore:
            note = f"bad_chunk at offset {ev['offset']}"
            self._note_failure(now, f"bad chunk on {id[:8]}", id=id, worn=row["state"] != "offloading")
            if not self.cfg.apply:
                log.error("dry run: would fail %s: %s", id, note)
                self._spawn_switch_or(id, "bad_chunk", None)  # logs what it would do
                return
            if not self.state.update_if(db, id, row["state"], state="failed", restore_note=note):
                ev["held"] = True  # the row moved on under us: look again next pass
                self.pending_bad[id] = ev
                return
            self.state.log_event(db, id, "bad_chunk", {"offset": ev["offset"]})
            self._alert("bad_chunk", id, offset=ev["offset"], lib_path=row.get("lib_path"))
            self._spawn_switch_or(id, "bad_chunk", lambda: self._auto_restore(id, "bad_chunk"))
            return
        note = f"bad_chunk at offset {ev['offset']}; promote requested"
        self._note_failure(now, f"bad chunk on {id[:8]}", id=id, worn=row["state"] != "offloading")
        if not self.cfg.apply:
            log.error("dry run: would flag %s for promote: %s", id, note)
            if not row.get("twin_nzb_path"):  # the switch only: the promote tries failover first
                self._spawn_switch_or(id, "bad_chunk", None, replace=False)
            return
        if not self.state.update_if(db, id, row["state"], restore_note=note):
            ev["held"] = True  # the row moved on under us: look again next pass
            self.pending_bad[id] = ev
            return
        self.state.log_event(db, id, "bad_chunk", {"offset": ev["offset"]})
        self.flagged.add(id)
        self._kv_set(db, "flagged", sorted(self.flagged))
        self._alert("bad_chunk", id, offset=ev["offset"], lib_path=row.get("lib_path"))
        if not row.get("twin_nzb_path"):  # with a twin the promote tries it first and decides
            # the switch only: a swap for a substitute waits until the promote (failover, the
            # twin) ended unobtainable, which `replace_or_lost` covers
            self._spawn_switch_or(id, "bad_chunk", None, replace=False)

    def _recheck_then_fail(self, id, ev):
        """Read the chunk again; only when that fails too is the row failed (and, with
        auto-restore, swapped for the restore path's release)."""
        try:
            db = self._open()
            row = self.state.get(db, id)
            if row is None or row["state"] not in ("offloaded", "promoting"):
                return
            try:
                good = bool(self.deps.recheck(db, row, ev.get("offset")))
            except Exception as e:  # cannot tell: the old behaviour, fail
                log.error("recheck %s raised %s: %s", id, type(e).__name__, e)
                good = False
            if good:
                log.warning("%s: bad chunk at offset %s reads right again; the row stays", id,
                            ev.get("offset"))
                self.state.log_event(db, id, "bad_chunk_recovered", {"offset": ev.get("offset")})
                return
            row = self.state.get(db, id)  # it may have moved in the pauses
            if row is None or row["state"] not in ("offloaded", "promoting"):
                return
            if id in self.promote_running or id in self.demote_running:
                ev["held"] = True  # their writes would race ours: look again next pass
                self.pending_bad[id] = ev
                return
            self._fail_bad_chunk(db, id, row, ev, self.clock())
        except Exception as e:
            log.error("bad chunk recheck of %s died: %s: %s", id, type(e).__name__, e)
        finally:
            with self.mu:
                self.rechecking.discard(id)

    def _bad_before_punch(self, id, ev):
        """A bad chunk on an offload that has not punched yet: the stub still holds every byte,
        so the row is neither failed nor restored (a restore would swap the file for another
        release and the orphan cleanup would later delete the intact stub). It is promoted:
        ops swaps the whole stub back in without fetching from the remote, and the offload
        cannot go on to punch the only good copy."""
        log.warning("%s: bad chunk at offset %s before the punch; swapping the whole stub back",
                    id, ev.get("offset"))
        if not self.cfg.apply:
            log.error("dry run: would promote %s from its whole stub", id)
            return
        with self.mu:
            if id in self.promote_running or id in self.demote_running:
                ev["held"] = True
                self.pending_bad[id] = ev
                return
            self.promote_running.add(id)
            self.promote_started[id] = self.clock()
        try:
            self.state.log_event(self.db(), id, "bad_chunk_before_punch", {"offset": ev.get("offset")})
            self._spawn(lambda: self._stub_back_worker(id))
        except BaseException:
            # no worker runs: an id left "running" stops its promotes, its demote and its marker until
            # a restart. The event is kept for the next pass.
            with self.mu:
                self.promote_running.discard(id)
                self.promote_started.pop(id, None)
            ev["held"] = True
            self.pending_bad[id] = ev
            raise

    def _stub_back_worker(self, id):
        try:
            self._promote_one(self._open(), id, None)
        except Exception as e:
            log.error("promote of %s from its stub died: %s: %s", id, type(e).__name__, e)
            with self.mu:
                self.promote_running.discard(id)
                self.promote_started.pop(id, None)

    # ---- nightly register

    def _register(self, db, now):
        """Run register once per night, before the demote window opens. Until a run
        succeeds, that night's demotes are blocked.

        A run that raised, or that an arr did not answer (errors > 0), is tried again
        REGISTER_RETRY later, up to REGISTER_TRIES a night: after a restart the arrs and
        Plex can still be starting. Any other unhealthy result (files missing, nothing
        listed) is not retried. The alert goes out when no try is left."""
        reg = self.deps.register
        if reg is None:
            return
        start = next_night_start(now, self.cfg.window)
        if now < start - REGISTER_LEAD:
            # a start-up in the break: the night that counts is registered once, with the usual tries
            if not self.serving or self.register_state["start"] not in (None, night_of(now, self.cfg.window)):
                return
            start = night_of(now, self.cfg.window)
        st = self.register_state
        if st["start"] != start:
            st = self.register_state = {"start": start, "ok": False, "tries": 0, "retry_at": 0.0}
        elif st["ok"] or st["tries"] >= REGISTER_TRIES or now < st["retry_at"]:
            return
        st["tries"] += 1
        st["retry_at"] = now + REGISTER_RETRY
        last = st["tries"] >= REGISTER_TRIES
        again = "no demotes tonight" if last else f"trying again in {int(REGISTER_RETRY // 60)} min"
        try:
            res = reg(db, self.cfg.apply)
        except Exception as e:
            log.error("register failed (%s: %s); %s", type(e).__name__, e, again)
            if last:
                self._register_alert(f"{type(e).__name__}: {e}")
            return
        bad = self._register_verdict(res)
        if bad:
            transient = isinstance(res, dict) and isinstance(res.get("errors"), int) \
                and not isinstance(res["errors"], bool) and res["errors"] > 0
            if not transient:
                st["tries"] = REGISTER_TRIES
            log.error("register unhealthy (%s); %s: %s", bad,
                      again if transient else "no demotes tonight",
                      json.dumps(res, sort_keys=True, default=str))
            if last or not transient:
                self._register_alert(bad, result=res)
            return
        st["ok"] = True
        self.register_ok_ts = now
        log.info("register done%s: %s", f" on try {st['tries']}" if st["tries"] > 1 else "",
                 json.dumps(res, sort_keys=True, default=str))

    @staticmethod
    def _register_verdict(res) -> str:
        """"" when the register result is healthy, else why not. Fails closed: a result
        that is not a dict, lacks a required key, holds a non-int, or lists nothing is bad."""
        if not isinstance(res, dict):
            return f"register returned {type(res).__name__}, not a dict"
        for k in REGISTER_KEYS:
            v = res.get(k)
            if k not in res or isinstance(v, bool) or not isinstance(v, int) or v < 0:
                return f"register result key {k!r} is missing or not a count"
        if res["errors"] > 0:
            return f"{res['errors']} errors"
        if res["listed"] == 0:
            return "register listed no files"
        unmatched = res["missing_local"] + res["ambiguous"]
        if unmatched > REGISTER_BAD_FRAC * res["listed"]:
            return f"{unmatched} of {res['listed']} listed files missing or ambiguous"
        return ""

    def _register_alert(self, why, **detail):
        if self.cfg.apply:
            self._alert("register_failed", "register", reason=why, **detail)

    def _seed_alerted(self):
        """After a restart, ops events already alerted stay alerted."""
        try:
            with open(self.cfg.alerts) as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("kind") in ONCE_KINDS:
                        self.ops_alerted.add((r["kind"], str(r.get("id"))))
        except OSError:
            pass

    def _ops_events(self, db):
        """Read the events table incrementally (from the last row id). Alert once per id
        for promote_short_remote and takeover_orphan; collect weekly_flag ids for promote."""
        read = getattr(self.state, "events", None)
        if not callable(read):
            return
        try:
            evs = read(db, after_seq=min(self.ops_seq, self.flag_seq))
        except Exception as e:
            log.error("cannot read ops events: %s", type(e).__name__)
            return
        for e in evs:
            kind, id = e.get("kind"), str(e.get("id"))
            seq = int(e.get("seq") or 0)
            if kind == "weekly_flag" and seq > self.flag_seq:
                self.flagged.add(id)
            elif kind == "torrent_seeders_unknown" and seq > self.ops_seq and self.cfg.apply:
                self._alert(kind, id, **(e.get("detail") or {}))  # once per spell: the event is the dedupe
            elif kind in ALERT_EVENTS and seq > self.ops_seq:
                self._once(kind, id, **(e.get("detail") or {}))
                if kind == "promote_short_remote":
                    self._auto_restore(id, kind)
        top = max([int(e.get("seq") or 0) for e in evs] + [0])
        self.ops_seq = max(self.ops_seq, top)
        self.flag_seq = max(self.flag_seq, top)
        self._kv_set(db, "ops_seq", self.ops_seq)
        self._kv_set(db, "weekly_flag_cursor", self.flag_seq)
        self._kv_set(db, "flagged", sorted(self.flagged))

    def _find_disk(self, r):
        """Every disk path of a row's share path. With no TIERING_PATH_MAP the share path
        is used as is, as ops does."""
        lib = r.get("lib_path") or ""
        if self.cfg.path_map:
            return paths.disk_paths(lib, self.cfg.path_map)
        return [lib] if lib and os.path.lexists(lib) else []

    def _log_skip(self, r, found):
        lib = r.get("lib_path")
        if lib not in self.skipped_paths:
            self.skipped_paths.add(lib)
            log.warning("skipping %s: lib_path maps to %d disk paths, need exactly 1 (%s)",
                        r["id"], len(found), lib)

    def _resolve_disk(self, r):
        """The one disk path for a row's share path, or None (logged once per pass)."""
        found = self._find_disk(r)
        if len(found) == 1:
            return found[0]
        self._log_skip(r, found)
        return None

    # ---- the pass

    def run_pass(self, wait: bool = False) -> dict:
        now = self.clock()
        self.last_pass = now
        self.passes += 1
        try:
            return self._pass(now, wait)
        finally:
            self._heartbeat(now)

    def _arr_guard(self, db, hold=False):
        """Radarr/Sonarr refresh must not rescan while tierfs or AltMount is down (arr_guard).
        Whatever the apply setting: a dry run or a --once pass must still put back a setting a
        stopped runner held, and guard links that already exist (it engages only while offloaded
        links exist). A held arr that is no longer configured is alerted once per process."""
        try:
            from . import arr_guard
            out = (arr_guard.hold if hold else arr_guard.tick)(db, now=self.clock())
            for name, res in arr_guard.unmatched(out).items():
                with self.mu:
                    if name in self.guard_alerted:
                        continue
                    self.guard_alerted.add(name)
                fix = ("configure it again (same URL or API key) and it is put back; or set "
                       "Rescan Folder after Refresh back by hand and run "
                       f"python -m offload.arr_guard --forget {name}")
                if self.cfg.apply:
                    self._alert("arr_guard_unmatched", name, what=res, fix=fix)
                else:
                    log.error("dry run: arr_guard_unmatched %s: %s; %s", name, res, fix)
        except Exception as e:  # noqa: BLE001
            log.warning("arr guard: %s", type(e).__name__)

    def _arr_guard_forever(self):
        """arr_guard on its own short timer (cfg.arr_guard_s), so a long pass never delays the
        hold after the stack goes down. Its own db connection: sqlite keeps one per thread."""
        db = None
        try:
            db = self._open()
            while not self.stop.is_set():
                self._arr_guard(db)
                self.stop.wait(self.cfg.arr_guard_s)
        except Exception as e:  # noqa: BLE001
            log.warning("arr guard timer: %s", type(e).__name__)
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:  # noqa: BLE001
                    pass

    def _cue_gap_backfill(self, rows):
        """Manifests written before cue_gap and cue_next existed get them: at most CUE_GAP_BATCH per pass, only
        offloaded rows with a settled (not pending) manifest. A manifest that changed while the stub
        was read, or whose row is being promoted, is left for the next pass. One whose gap cannot be told, or
        that is broken in any way, is not tried again until it changes, and never stops the pass."""
        cfg = self.cfg
        if not (cfg.cue_gap_backfill and cfg.apply and cfg.manifests):
            return
        done = skipped = 0
        stop = time.monotonic() + CUE_GAP_SECS
        # a manifest with nothing to add is not opened again until it changes: this runs at every pass
        seen = self.__dict__.setdefault("cue_gap_seen", {})
        for r in rows:
            if done >= CUE_GAP_BATCH or time.monotonic() > stop:
                break
            if r["state"] != "offloaded":
                continue
            mpath = ops.manifest_path(cfg.manifests, r["id"])
            key = _stat_key(mpath)
            if key is None or seen.get(r["id"]) == key:
                continue
            try:
                before = os.stat(mpath).st_mtime_ns
                with open(mpath) as f:
                    man = json.load(f)
                if man.get("pending") or not man.get("stub_path") or _cue_next_fits(man):
                    seen[r["id"]] = key
                    continue
                keys = stitch.cue_keys(man["stub_path"], int(man.get("head_len") or 0), man["chunk_size"], man["size"] - man["tail_len"])
                if not keys:
                    seen[r["id"]] = key
                    skipped += 1
                    continue
                with self.mu:
                    if r["id"] in self.promote_running or r["id"] in self.demote_running:
                        continue
                    # no promote starts meanwhile: this write would undo its removal of the manifest. Not
                    # the id lock: a want that finds that held is not tried again for WANT_SPACING
                    self.demote_running.add(r["id"])
                try:
                    with open(mpath) as f:
                        again = json.load(f)
                    if os.stat(mpath).st_mtime_ns != before or again != man:
                        continue
                    man.update(keys)
                    ops.write_manifest(cfg.manifests, man)
                    done += 1
                finally:
                    with self.mu:
                        self.demote_running.discard(r["id"])
            except Exception as e:  # noqa: BLE001
                seen[r["id"]] = key
                log.warning("cue_gap backfill: the manifest of %s: %s", r["id"], type(e).__name__)
        if done or skipped:
            log.info("cue_gap backfill: %d written, %d unknown", done, skipped)

    def _nzb_state(self) -> str:
        return os.environ.get("TIERING_NEWZNAB_STATE") or os.path.join(os.path.dirname(os.path.abspath(self.cfg.db)), "newznab_state.json")

    def _nzb_brake(self):
        """Two things that stop NZB downloads and need a person, one alert each: a repeat of one NZB stopped a site (nzb-brake
        beside the indexer state; delete the file to clear it), and the list of downloaded NZBs is gone, empty or not writable."""
        state = self._nzb_state()
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(state)), "nzb-brake")) as f:
                sites = {":".join(ln.split("\t")[:2]) for ln in f if ln.strip()}  # site and the time of the stop: a second stop alerts again
        except OSError:
            sites = set()
        for site in sorted(sites):
            self._once("nzb_repeat_stopped", site, reason="one NZB was downloaded twice from a search site: downloads from it are off "
                       "until the file nzb-brake beside newznab_state.json is deleted")
        try:
            problem = newznab.NzbStore(state).list_problem()
        except Exception:  # noqa: BLE001
            problem = ""
        if problem:
            self._once("nzb_list_problem", f"{problem}:{time.strftime('%Y-%m-%d')}", reason=f"the list of downloaded NZBs is {problem}: no NZB is downloaded until it is restored")

    def _pass(self, now, wait):
        db = self.db()
        cfg, st = self.cfg, self.state
        self._arr_guard(db)
        self._nzb_brake()
        self._retry_scans(db)
        self._torrent_janitor(db, now)
        self.refresh_only_paths()
        self._load_persisted(db)
        self._swaps()
        self._settle_short(db)
        needs.poll(self)
        self._resume_hashes()
        self._watch_tierfs()
        self._bg_budget_alert(db)
        self.skipped_paths = set()
        self._register(db, now)
        self._weekly(db, now)
        self._lost_pass(db, now)
        self._strike_pending(db)
        self._format_pass(db)
        self._stitched_pass(db, now)
        data, complete = self._read_plex(now)
        items = data["items"]
        if items is None:
            self.complete = False
            self.promote_todo.clear()
            with self.demote_cv:  # workers iterate it under this lock
                self.demote_todo.clear()
            # a waiting player's bad chunk and failed row need no Plex data: not held up by Plex
            self._bad_chunks(db, now)
            self._sync_markers(db, st.list_files(db))
            raise RuntimeError("library read failed; pass skipped")

        rows = st.list_files(db)
        self._reconcile(db, rows, now)
        self._orphans(db, rows, now)
        self._lost_missing_l(db, rows)
        self._bad_chunks(db, now)
        self._ops_events(db)
        rows = st.list_files(db)
        self._sync_markers(db, rows)
        self._cue_gap_backfill(rows)

        path_rks = {}
        by_rk_item = {}
        path_ms = {}
        for it in items:
            by_rk_item[str(it["ratingKey"])] = it
            for f in it.get("files") or []:  # Plex's path is the share path
                lst = path_rks.setdefault(f, [])
                if str(it["ratingKey"]) not in lst:
                    lst.append(str(it["ratingKey"]))
            path_ms.update(it.get("durations") or {})
        self._plex_scan(db, rows, now, path_rks, by_rk_item)
        self.durations = {r["id"]: path_ms[r["lib_path"]] for r in rows
                          if path_ms.get(r.get("lib_path"))}
        rows_by_rk: dict = {}
        id_to_rk = {}
        share_groups = []
        imported = {}
        for r in rows:
            if _unlinked(r):
                continue  # not Plex's file yet: never promoted, demoted or wanted
            rks = sorted(path_rks.get(r.get("lib_path")) or [], key=lambda k: (len(k), k))
            rk = rks[0] if rks else r.get("rating_key")
            if rk is None:
                continue
            rk = str(rk)
            if cfg.apply and r.get("rating_key") != rk:
                st.upsert(db, {"id": r["id"], "rating_key": rk})
            r["rating_key"] = rk
            id_to_rk[r["id"]] = rk
            # a file two Plex items point to is under each of them
            for k in (rks or [rk]):
                rows_by_rk.setdefault(k, [])
                if r not in rows_by_rk[k]:
                    rows_by_rk[k].append(r)
                if r.get("imported_ts"):
                    imported[k] = max(imported.get(k, 0.0), float(r["imported_ts"]))
            if len(rks) > 1:
                share_groups.append(set(rks))
        items = hotset.with_imports(items, imported)
        by_rk_item = {str(it["ratingKey"]): it for it in items}

        self._session_wants(data["sessions"] or [], rows_by_rk, now)

        synced = {}
        if cfg.events:
            try:
                synced = plex_watch.read_tierfs_events(
                    cfg.events, now - cfg.hot.idle_days * DAY, id_to_rk)
            except Exception as e:
                complete = False
                log.error("tierfs events read failed: %s", type(e).__name__)
        added = {rk: it.get("addedAt") for rk, it in by_rk_item.items()}
        for rk, ts in self._local_reads(db, now, rows, id_to_rk, added, complete).items():
            synced[rk] = max(synced.get(rk, 0.0), ts)
        plays = list(data["plays"] or [])
        for p in data["progress"] or []:
            # in progress is active now, however long ago it was last viewed: it is never idle
            plays.append({**p, "viewedAt": now})
        plays = self._own_plays(db, now, data, plays, synced)

        desired = hotset.desired_whole(items, plays, data["sessions"] or [],
                                       data["deck"] or [], synced, now, cfg.hot)
        desired = hotset.share_file(desired, share_groups)
        never = {s.lower() for s in cfg.hot.never_sections}
        offloaded_rks, whole_rks = set(), set()
        for rk, rs in rows_by_rk.items():
            if any(r["state"] in ACTIVE_STATES and r["id"] not in self.demote_running
                   for r in rs):
                offloaded_rks.add(rk)
            elif all(r["state"] == "whole" for r in rs):
                it = by_rk_item.get(rk)
                sec = str((it or {}).get("section") or "").strip().lower()
                if it is not None and sec not in never:
                    whole_rks.add(rk)
        # half a year of keeping is for what is whole; an offloaded file is fetched back only for a play (or a session,
        # or a next episode of one) from this version on: the plays before it were judged at 60 days
        try:
            since = self.state.kv_get(db, "watch_ahead_since", None)
        except Exception as e:  # a failed read is not "never stored": the start time stays, this pass uses now
            log.error("kv read watch_ahead_since failed: %s", type(e).__name__)
            since = now
        else:
            if since is None:
                since = now
                self._kv_set(db, "watch_ahead_since", now)
        idle = cfg.hot.idle_days * DAY
        old = {rk for rk in offloaded_rks if rk in desired
               and desired[rk][0].split(":")[0] in ("played", "season", "next-eps", "next-season")
               and desired[rk][1] - idle < since}
        acts = hotset.plan_actions(desired, set(offloaded_rks) - old, whole_rks, now)

        # ---- promotes
        order = self._order_promotes([a for a in acts if a.kind == "promote"],
                                     by_rk_item, data["sessions"] or [])
        pjobs = []
        planned = set()  # a file two Plex items share is promoted once
        for a in order:
            for r in sorted(rows_by_rk[a.rating_key], key=lambda r: r["id"]):
                if r["state"] in ACTIVE_STATES and r["id"] not in self.demote_running \
                        and r["id"] not in planned:
                    planned.add(r["id"])
                    pjobs.append((a, r))
        # a promote already under way is always resumed; a weekly-flagged row is promoted
        # whether or not the hot set wants it (the remote copy is the one at risk)
        queued = {r["id"] for _, r in pjobs}
        extra = [r for r in rows if r["id"] not in queued and r["id"] not in self.demote_running
                 and (r["state"] == "promoting"
                      or (r["state"] in ACTIVE_STATES and r["id"] in self.flagged))]
        pjobs = [(hotset.Action("promote", r.get("rating_key"),
                                "flagged" if r["id"] in self.flagged else "resume", 1), r)
                 for r in sorted(extra, key=lambda r: r["id"])] + pjobs
        # a release that was never hashed is fetched whole only for a viewer (_want), not because it is new
        held = {r["id"] for _, r in pjobs if r["state"] == "offloaded" and self._hash_pending(r["id"])}
        for id in held - self.hash_waiting:
            self.hash_waiting.add(id)
            log.info("promote %s waits for a viewer: the release was never hashed", id)
        pjobs = [(a, r) for a, r in pjobs if r["id"] not in held]
        pjobs = [(a, r) for a, r in pjobs if not (r["state"] == "offloaded" and _test_hold(r["id"]))]
        self.ahead_first = {r["id"] for a, r in pjobs if a.priority <= 1}
        keep = {r["id"] for r in rows if r["state"] in ACTIVE_STATES}
        if self.flagged - keep:  # promoted, gone or no longer ours
            self.flagged &= keep
            self._kv_set(db, "flagged", sorted(self.flagged))
        for id, t0 in list(self.promote_started.items()):
            if now - t0 > STUCK_AFTER:
                self._once("promote_stuck", id, running_seconds=int(now - t0))
        for a, r in pjobs:
            log.info("plan: promote %s rk=%s id=%s (%s)", r["lib_path"], a.rating_key,
                     r["id"], a.reason)
        pkeys = {r["id"]: self._demote_key(f[0]) if len(f := self._find_disk(r)) == 1 else "?" for _, r in pjobs}
        with self.mu:
            self.complete = complete
            self.desired_rks = set(desired)
            self.live_rks = {str(s_.get("ratingKey")) for s_ in data["sessions"] or []}
            self.promote_todo = deque(r["id"] for _, r in pjobs)
            self.promote_key = pkeys
            self._rows = {r["id"]: r for _, r in pjobs}
        if cfg.apply:
            self._spawn_promote_workers()

        # ---- demotes
        dcands, seen = [], set()
        for a in acts:
            if a.kind == "demote":
                for r in sorted(rows_by_rk[a.rating_key], key=lambda r: r["id"]):
                    if r["id"] not in seen:
                        seen.add(r["id"])
                        dcands.append(r)
        for r in rows:  # an offload a crash left half done is resumed, not restarted
            if r["state"] == "offloading":
                dcands.insert(0, r)
        # a test setup's rows go first, on the requests' own night (_may_demote lets them past the allowlist)
        reqs = self._requests(db, now, rows) if cfg.apply else []
        dcands = reqs + [r for r in dcands if r["id"] not in self.req_active]
        if self.classgate and cfg.only_paths and not self.only_blocked:
            self.classgate.refresh()
            try:
                self._exact_admit(dcands, now)
            except Exception as e:  # noqa: BLE001  # the movies the report calls as-is go on
                log.warning("exact-copy admission failed: %s", type(e).__name__)
        if cfg.only_paths or cfg.only_spec or self.only_blocked:  # before disk, qualify or anything remote: others never offload
            kept = [r for r in dcands if self._may_demote(r)]
            if self.classgate and cfg.only_paths and not self.only_blocked and self._demote_block(now, key="?") == "":
                on = {r["id"] for r in kept}  # listed files need no class: they would hold a new format's files up for days
                self.classgate.fill_bg(r for r in dcands if r["state"] == "whole" and r["id"] not in on)
            if not cfg.apply:
                for r in dcands:
                    if not self._may_demote(r):
                        log.debug("plan: demote %s id=%s skipped: not in TIERING_ONLY_PATHS",
                                  r["lib_path"], r["id"])
                if len(kept) != len(dcands):
                    log.info("demotes skipped by TIERING_ONLY_PATHS: %d", len(dcands) - len(kept))
            dcands = kept
        if self.plexdone:
            asked = [r for r in dcands if r["id"] not in self.req_active]
            dcands = [r for r in dcands if r["id"] in self.req_active] + self.plexdone.ready(asked, now)
        disk, disk_key = {}, {}  # built aside and swapped in once: demote workers read them meanwhile
        usable = []
        for r in dcands:
            d = self._resolve_disk(r)
            if d is not None:
                disk[r["id"]] = d
                disk_key[r["id"]] = self._demote_key(d)
                usable.append(r)
        with self.mu:
            self.disk, self.disk_key = disk, disk_key
        dcands = usable
        for r in reqs:
            if r not in dcands and r["id"] in self.req_active:  # it may have ended meanwhile
                self._req_set(self.req_active[r["id"]], r["id"], "refused", "no single disk path")
        # a promote sitting in its retry delay (or held as lost) cannot start: it must not block demotes
        # one planned now holds its disk this pass even when it has already finished
        held = self._promote_disks(r["id"] for _, r in pjobs if self.retry_after.get(r["id"], 0) <= now
                                   and r["id"] not in self.lost_hold)
        pending = "a promote is pending" if "?" in held else ""
        block = self._demote_block(now) or pending
        n = self._tonight(now)
        tried = n.setdefault("tried", []) if n is not None else []
        with self.mu:  # nzb_/import_unsure rows wait out their retry delay
            waiting = {i for i, (s, _, t) in self.unsure_retry.items()
                       if n is not None and s == n["start"] and t > now}
        # the same list when demotes may not run: the look-ahead works it (below); a refused file takes no slot
        todo = [r for r in dcands if r["id"] not in waiting and r["id"] not in self.req_active and (
            r["id"] not in tried or (r["state"] == "offloading" and r["id"] in self.resume_ok))
            and (r["state"] == "offloading" or not self._nzb_missed(r["id"], now))]  # a resume is not a new search
        rblock = (self._demote_block(now, req=True) or pending) if self.req_active else ""
        if rblock != self.last_req_block:
            log.info("requested demotes skipped: %s", rblock) if rblock else log.info("requested demotes may run")
            self.last_req_block = rblock
        with self.mu:
            rwait = {i for i, (_, _, t) in self.unsure_retry.items() if t > now}  # a qualify the indexers could not answer
            rtried = set(self.req_night["tried"])
        rtodo = [] if rblock else [r for r in dcands if r["id"] in self.req_active and r["id"] not in rtried | rwait]
        # Said once when the reason changes, not on every pass (a failure early in the night
        # otherwise repeats its line every minute until morning).
        said = block or "; ".join(
            [f"on {k}: a promote is pending" for k in sorted(map(str, held))]
            + ["files that need a search: the indexers could not answer a qualify"] * (now < self.night.get("indexers_hold", 0.0)))
        if said != self.last_block:
            if said:
                log.info("demotes skipped: %s", said)
            elif self.last_block is not None:
                log.info("demotes may run again (was: %s)", self.last_block)
            self.last_block = said
        heads, skipped = {}, collections.Counter()
        for r in todo:
            if r["state"] == "offloading":
                continue  # its head was set when it started
            frac, why = self._head_frac(r)
            if frac is None:
                log.debug("demote %s skipped: %s", r["id"], why)
                skipped[why] += 1
            else:
                heads[r["id"]] = frac
        if skipped and not block:  # one line a pass, not one per file: most of a TV library is short
            log.info("demotes skipped by the head rule: %s",
                     ", ".join(f"{k} {v}" for k, v in sorted(skipped.items())))
        todo = [r for r in todo if r["state"] == "offloading" or r["id"] in heads]
        # Largest first: a try costs about the same at any size, so the window's tries move the most
        # bytes. By folder, in the order above inside it: a season's episodes share a pack's NZB, and
        # the client keeps only the last 16 it paid a grab for. A resume keeps its place at the front.
        big = collections.Counter()  # folder -> its largest file
        for r in todo:
            d = os.path.dirname(r["lib_path"])
            big[d] = max(big[d], int(r.get("size") or 0))
        # Movies before TV: Penn's order of 2026-12-25, until the movies are done.
        todo.sort(key=lambda r: (r["state"] != "offloading", r.get("kind") != "movie",
                                 -big[os.path.dirname(r["lib_path"])], os.path.dirname(r["lib_path"])))
        with self.mu:
            self.ahead_ids = [r["id"] for r in todo if r["state"] == "whole"][:AHEAD_FILES]
            # waiting episodes per show and season: from 6 on one season search answers them all
            self.season_waiting = collections.Counter(
                (str(r["tvdb_id"]), r["season"]) for r in todo
                if r["state"] == "whole" and r.get("kind") == "episode" and r.get("tvdb_id") and r.get("season") is not None)
        if block:
            todo = []
        todo = [r for r in rtodo + todo if not self._disk_held(held, disk_key[r["id"]])]
        if not cfg.apply:
            used = n["bytes"] if n else 0
            for r in todo:
                size = int(r.get("size") or 0)
                if used + size > cfg.demote_bytes_per_night:
                    continue  # as the worker does: a smaller row behind it may still fit
                used += size
                log.info("plan: demote %s id=%s (idle, %d bytes, head %d%%)", self.disk[r["id"]],
                         r["id"], size, round(100 * heads.get(r["id"], 0)))
        else:
            with self.mu:
                self.demote_todo = deque(r["id"] for r in todo)
            with self.demote_cv:
                self.demote_cv.notify_all()  # a waiting worker sees the new queue now
            self._spawn_demote_worker()
            if not block:
                self._spawn_short(db, rows)

        self.counts = {"promotes_planned": len(pjobs), "promotes_running": len(self.promote_running),
                       "demotes_planned": len(todo), "demote_blocked": block,
                       "plex_complete": complete, "night_bytes": (n or {}).get("bytes", 0),
                       "slot_timeouts": self.slot_timeouts,
                       "whole_reads_20h": self.reads.used(),
                       "paths_skipped": len(self.skipped_paths),
                       "episodes_waiting_for_copies": self._kv_get(db, backups.WAITING, None)}
        if complete:
            self.last_ok = now
        if wait:
            self.join()
        return self.counts

    def _head_frac(self, row, short=False):
        """The head share for a new offload: the smaller of 20 % and TIERING_HEAD_MIN_S (`short`:
        TIERING_SHORT_START_S) of play time, so a
        player always starts with that much on local disk. The play time is Plex's, else the
        one Radarr or Sonarr measured from the file (``play_ms``; never a show's listed slot
        length, which runs longer than the file and would shrink the head). (None, why) when
        neither has one or the file plays under TIERING_MIN_PLAY_S (a half-hour show)."""
        ms = self.durations.get(row["id"]) or row.get("play_ms")
        if not ms or ms <= 0:
            return None, "no play time from Plex or the arr (the head is sized by it)"
        if ms < self.cfg.min_play_s * 1000.0:
            return None, f"under {self.cfg.min_play_s / 60:.0f} minutes of play"
        return min(HEAD_FRAC, (self.cfg.short_start_s if short else self.cfg.head_min_s) * 1000.0 / ms), ""

    # ---- short start: an offloaded movie nobody watches gives up most of its local head (ops.shorten)

    def _settle_short(self, db):
        """Take back or finish what a crash left of a shorten. One under way holds the row's lock."""
        kv_list = getattr(self.state, "kv_list", None)
        if not (self.cfg.apply and self.cfg.manifests and kv_list):
            return
        for id in kv_list(db, ops.SHORTEN_KEY):
            try:
                with ops._id_lock(db, id) as mine:
                    if mine:
                        why = ops.settle_shorten(db, id, self.cfg.manifests)
                        log.info("shorten %s: settled after a stop%s", id, f"; not freed: {why}" if why else "")
            except Exception as e:  # noqa: BLE001  # the others still get their turn, this one again at the next pass
                log.error("shorten %s: not settled after a stop: %s: %s", id, type(e).__name__, e)

    def _short_why(self, db, id, stats, small=False) -> str:
        """Why row `id` may not get the short start (`small`: go fully remote) right now, "" when it may. ops.shorten asks before it reads the
        file and again right before it frees anything. `stats` holds the article checks of this run: they are not
        made twice."""
        from . import shortstart, substitute as sub
        row = self.state.get(db, id)
        if row is None or row["state"] != "offloaded" or row.get("kind") != "movie" and not small:
            return "not an offloaded movie"
        if _test_row(id):
            return "a test owns the row"
        with self.mu:
            if any(id in s for s in (self.promote_running, self.replacing, self.switching, self.night_swaps, self.grabbing,
                                     self.page_fix, self.page_wait, self.stitching, self.flagged, self.lost_hold)):
                return "a fetch, rebuild or swap of it is under way"
        if ops.grab_running(db, id):
            return "a restore or swap of it is under way"
        swaps = list(sub.journal_all(db).items()) + list(sub.undo_all(db).items())
        if any(id == k or id == r.get("old") for k, r in swaps):
            return "a swap of it is not settled or can still be undone"
        if not small:
            if not (spares := shortstart.spares(db, row)):
                return "no other release is known"
            if why := shortstart.unquiet(db, row.get("rating_key"), self.clock()):
                return why
        if self._someone_watching(row, self.clock()):
            return "the file is open"
        if not self._plex_idle(row):
            return "Plex plays it, or did not answer"

        def whole(p):
            if p not in stats:
                try:
                    stats[p] = self.deps.stat_both(p) if small else shortstart.found(self.deps.stat_each(p))
                except nntp_stat.NntpUnavailable:
                    return False
            return stats[p]

        def pool(ids):
            if "pool" not in stats:
                try:
                    stats["pool"] = self.deps.stat_pool(ids)
                except nntp_stat.NntpUnavailable:
                    return None
            return stats["pool"]
        if small:
            return shortstart.copies(db, row, ops._read_restore_nzb, whole, self.deps.stat_pool and pool) or (
                "no alternative stands imported yet (the nightly proof makes it; the file goes fully remote once it does)"
                if row.get("kind") in sub.STAND_KINDS and not sub.stands(db, row) else "")
        if not row.get("nzb_path") or not whole(row["nzb_path"]):
            return "not every article of its own release was found"
        return "" if any(map(whole, spares)) else "no other release has every article"

    def _shorten(self, db, id, apply, head_min_s):
        row, stats = self.state.get(db, id) or {}, {}
        if (self.deps.stat_each if head_min_s else self.deps.stat_both) is None:
            return ops.Result(False, row.get("state"), 0, "no provider can be asked for articles")
        return ops.shorten(db, id, self.cfg.manifests, play_ms=self.durations.get(id) or row.get("play_ms"),
                           head_min_s=head_min_s, ok=lambda: self._short_why(db, id, stats, not head_min_s), apply=apply,
                           stop=lambda: self.stop.is_set() or self._is_watched(id))

    def _short_gain(self, row) -> int:
        ms = self.durations.get(row["id"]) or row.get("play_ms")
        if row["state"] != "offloaded" or row.get("punch_lo") is None or not ms:
            return 0
        if self.cfg.fully_remote:
            return 0 if ops.is_small(self.cfg.manifests, row["id"]) else row["head_len"] - ops.small_start(row["size"], ms)
        if row.get("kind") != "movie":
            return 0
        return int(row["head_len"] - row["size"] * ops.head_share(ms, self.cfg.short_start_s))

    def _ends_room(self, db, n) -> bool:
        """Book one file's cue-aligned ends: at most ENDS_NIGHT a night, in the day's limit for new copies, behind the lost
        files that wait for room there. No room: none is asked for an hour."""
        from . import substitute as sub
        now = self.clock()
        night = self._tonight(now)
        if night.get("ends", 0) + n > ENDS_NIGHT or not sub.copy_room(
                db, n, sub.day_bytes(os.environ) - waiting(db), now, True):
            self.ends_next = now + 3600
            return False
        with self.mu:
            night["ends"] = night.get("ends", 0) + n
            self._save_night()
        return True

    def _spawn_short(self, db, rows):
        """The night's small work on offloaded rows: first the cue-aligned ends of those that came in without them, movies
        before TV (a few MB each, `_ends_room`; a row is asked once a night), then the short starts, or with
        TIERING_FULLY_REMOTE every file that may give its local start up, movies before TV. That needs the ends too."""
        now = self.clock()
        night = self._tonight(now)
        done = night.get("short") or {}
        todo = [] if self.deps.seams is None else sorted(
            (r for r in rows if r["id"] not in done and r["state"] == "offloaded" and r.get("punch_lo") is None),
            key=lambda r: r.get("kind") != "movie")
        # the swap queue leaves this free
        self._kv_set(db, "ends_wait", [now, max(0, ENDS_NIGHT - night.get("ends", 0)) if todo else 0])
        if now < self.ends_next:
            todo = []
        if self.cfg.fully_remote or self.cfg.short_start_s and sum(done.values()) < self.cfg.short_per_night:
            todo += sorted((r for r in rows if r["id"] not in done and self._short_gain(r) > ops.CHUNK_SIZE),
                           key=lambda r: (r.get("kind") != "movie", -self._short_gain(r)))
        with self.mu:
            if self.short_running or not todo:
                return
            self.short_running = True
        try:
            self._spawn(lambda: self._short_night(todo))
        except BaseException:
            self.short_running = False
            raise

    def _short_night(self, todo):
        """One row at a time, the short starts by their saving. What stops a demote stops this."""
        try:
            from . import shortstart
            db, remote = self._open(), self.cfg.fully_remote
            for r in todo:
                id = r["id"]
                if remote and r.get("punch_lo") is not None and len(shortstart.others(db, r)) < shortstart.COPIES - 1:
                    continue  # not asked about tonight's articles, and not marked: its proof may come later tonight
                if r.get("punch_lo") is None and self.clock() < self.ends_next:
                    continue
                self._yield_to_watched()
                now = self.clock()
                why = "the service stops" if self.stop.is_set() else self._demote_block(now, key=self._demote_key(r["stub_path"]))
                if why:
                    log.info("short starts stopped: %s", why)
                    return
                done, ends = self._tonight(now).setdefault("short", {}), r.get("punch_lo") is None
                with self.mu:
                    if not ends and not remote and sum(done.values()) >= self.cfg.short_per_night:
                        return
                    if id in self.demote_running or id in self.promote_running or ends and _test_row(id):
                        continue
                    done[id] = False  # before the try: a crash in it is not repeated all night
                    self._save_night()
                    self.demote_running.add(id)  # a want meanwhile starts no promote; it is asked again below
                try:
                    t0, booked = self.clock(), []
                    res = self.deps.seams(db, id, lambda n: self._ends_room(db, n) and not booked.append(n)) if ends else self._shorten(
                        db, id, True, 0.0 if remote else self.cfg.short_start_s)
                    if booked and not res.ok:
                        from .substitute import copy_unbook
                        copy_unbook(db, booked[0], t0)
                finally:
                    with self.mu:
                        self.demote_running.discard(id)
                        if ends and self.clock() < self.ends_next:
                            done.pop(id, None)  # asked again when there is room
                            self._save_night()
                log.info("%s %s: %s", "cue-aligned ends" if ends else "shorten", id, res.reason)
                if res.ok and not ends:
                    with self.mu:
                        done[id] = True
                        self._save_night()
                if self._is_watched(id):
                    self._want({"ev": "want", "id": id, "ts": self.clock()})
        except Exception as e:  # noqa: BLE001
            log.error("short starts ended: %s: %s", type(e).__name__, e)
        finally:
            self.short_running = False

    @staticmethod
    def _order_promotes(acts, by_rk, sessions):
        """Live-session items first, then the episodes after the playing one, then the next
        season in episode order (the finale plays into it), then the earlier
        episodes (several live sessions take turns, so one viewer's long season never starves
        another's next episode), then everything else (plan order)."""
        live = [str(s["ratingKey"]) for s in sessions if s.get("ratingKey") is not None]
        want = {a.rating_key: a for a in acts}
        out, seen = [], set()

        def take(rk):
            if rk in want and rk not in seen:
                seen.add(rk)
                out.append(want[rk])

        for rk in sorted(live):
            take(rk)
        def ep_key(e):
            return (e.get("index") is None, e.get("index") or 0, str(e["ratingKey"]))

        def season(show, sn):
            return sorted((e for e in by_rk.values() if e.get("type") == "episode"
                           and e.get("grandparentRatingKey") == show
                           and e.get("parentIndex") == sn), key=ep_key)

        heads, tails = [], []
        for rk in sorted(live):
            it = by_rk.get(rk) or {}
            if it.get("type") != "episode":
                continue
            show, sn = it.get("grandparentRatingKey"), it.get("parentIndex")
            cur = it.get("index")
            eps = season(show, sn)
            if cur is None:
                ahead, behind = eps, []
            else:
                ahead = [e for e in eps if e.get("index") is not None and e["index"] >= cur]
                behind = [e for e in eps if e not in ahead]
            first = hotset.next_episodes(list(by_rk.values()), rk) + [str(e["ratingKey"]) for e in ahead]  # what auto-play opens next: the next five first, across the season's end
            if cur is not None and isinstance(sn, int) and sn > 0:  # the finale plays into it
                first.extend(str(e["ratingKey"]) for e in season(show, sn + 1))
            heads.append(first)
            tails.append([str(e["ratingKey"]) for e in behind])
        # round-robin over the sessions: one viewer's long season never starves another's next episode
        for i in range(max((len(h) for h in heads), default=0)):
            for h in heads:
                if i < len(h):
                    take(h[i])
        for t in tails:
            for rk in t:
                take(rk)
        for a in acts:
            take(a.rating_key)
        return out

    # ---- workers

    def _spawn(self, target):
        t = threading.Thread(target=target, daemon=True)
        with self._threads_mu:  # two spawns at once must not drop one from the list join() waits on
            self.threads = [x for x in self.threads if x.is_alive()] + [t]
            t.start()

    def join(self):
        while True:  # a thread may start another (the lost pass starts a restore)
            with self._threads_mu:
                alive = [t for t in self.threads if t.is_alive()]
            if not alive:
                return
            for t in alive:
                t.join()

    def _spawn_promote_workers(self):
        with self.mu:
            n = max(min(self.cfg.promote_concurrency - self.promote_workers,
                        len(self.promote_todo)), 0)
            self.promote_workers += n
        for i in range(n):
            try:
                self._spawn(self._promote_worker)
            except BaseException:  # no thread: a worker counted and never started is one fewer for good
                with self.mu:
                    self.promote_workers -= n - i
                raise

    def _next_promote(self):
        with self.mu:
            now = self.clock()
            while self.promote_todo:
                id = self.promote_todo.popleft()
                if id in self.promote_running or self.retry_after.get(id, 0) > now \
                        or id in self.demote_running or id in self.lost_hold or id in self.night_swaps:
                    continue
                self.promote_running.add(id)
                self.promote_started[id] = now
                return id, self._rows.get(id)
            return None, None

    def _backoff(self, id, what, reason):
        """Exponential retry delay (capped), and an alert after repeated failures."""
        with self.mu:
            n = self.fails[id] = self.fails.get(id, 0) + 1
            self.retry_after[id] = self.clock() + min(RETRY_DELAY * 2 ** (n - 1), BACKOFF_MAX)
        if n == FAIL_ALERT_AFTER:
            self._alert(f"{what}_retrying", id, failures=n, reason=reason)
        if n == NEEDS_AFTER:  # the longest wait has been reached: only a person can look at why
            then = "put it back on the library disk" if what == "promote" else "move it off the library disk"
            needs.need(self, f"{what}_gave_up", id, f"{what}:{id}", needs.title_of(self, id),
                       f"The automation tried to {then} {n} times over many hours and keeps failing. Last error: "
                       f"{str(reason)[:120]}. It still waits {int(BACKOFF_MAX // 3600)} hours between tries.",
                       ("retry", "restore", "leave") if what == "promote" else ("retry", "leave"))

    def _promote_worker(self):
        try:
            db = self._open()
            while not self.stop.is_set():
                id, row = self._next_promote()
                if id is None:
                    return
                self._promote_one(db, id, row)
        except Exception as e:
            self.worker_deaths += 1
            log.error("promote worker died: %s: %s", type(e).__name__, e)
            self._alert("promote_worker_died", "-", reason=f"{type(e).__name__}: {e}")
        finally:
            with self.mu:
                self.promote_workers -= 1

    def _promote_one(self, db, id, row, wanted=False):
        """Promote one row (already in promote_running). A wanted promote only runs for
        a row that is still offloaded or promoting; for a failed row the want writes the
        marker that ends the player's wait instead."""
        try:
            cur = self.state.get(db, id) or row
            if wanted and self._unservable(cur):
                # a player waits on a row no promote will fill: end the wait now (the marker),
                # not after TIERFS_WAIT_S
                self._fill_marker(db, cur, mine=True)
                return
            if cur is None or cur["state"] not in (ACTIVE_STATES if not wanted
                                                  else ("offloaded", "promoting")):
                return
            if not wanted and cur["state"] == "offloaded" and self._hash_pending(id):
                # a release that was never hashed: nobody watches, so its middle is not fetched ahead of
                # need. A viewer's promote makes the chunk list itself (ops._Unhashed).
                if id not in self.hash_waiting:
                    self.hash_waiting.add(id)
                    log.info("promote %s waits for a viewer: the release was never hashed", id)
                return
            if not wanted and not self._urgent(id):
                if id not in self.flagged and self._ahead_no_room(cur):
                    self.ahead_idle.add(id)
                    log.info("promote %s waits: the disk would be left with less than %d GB free", id,
                             self.cfg.ahead_keep_free_gb)
                    return
                first = id in self.ahead_first
                if not first:  # a row that is not a next episode never sits on a worker waiting: the next episode needs it
                    if self.ahead_first_n or not self.ahead_slot.acquire(blocking=False):
                        if id not in self.ahead_idle:
                            log.info("promote %s stays queued: the slot is taken", id)
                        self.ahead_idle.add(id)
                        return
                    self.ahead_holding.add(id)
                    self.ahead_idle.discard(id)
                else:
                    with self.mu:
                        self.ahead_first_n += 1
                    try:  # first come, first served among the next episodes; a viewer does not wait
                        while not self.stop.is_set() and not self._urgent(id):
                            if self.ahead_slot.acquire(timeout=1):
                                self.ahead_holding.add(id)
                                self.ahead_idle.discard(id)
                                break
                            self.ahead_idle.add(id)
                    finally:
                        with self.mu:
                            self.ahead_first_n -= 1
                with self.mu:
                    self.promote_started[id] = self.clock()  # the wait for the slot is not "stuck"
            log.info("promote start %s%s", id, " (wanted)" if wanted else "")
            if wanted:
                self._warm_alt(cur)
            self.reader_stub[id] = cur.get("stub_path")
            self.promote_dev[id] = self._dev(cur)
            # a test that ends mid-promote drops its marks: the promote's failure is still the test's
            self.test_marked[id] = {"row": _test_row(id), "unread": bool(_test_dead(id) or _test_unreadable(id)),
                                    "route": _test_route(id)}
            kw = {"want": lambda: self.want_off.get(id), "urgent": lambda: self._urgent(id),
                  "pause": lambda: (self._yield_to_watched(id), self._give_way(id)),
                  "stop": lambda: self.stop.is_set() or id in self.swap_first and not self._urgent(id)}
            res = self.deps.promote(db, cur, True, **{k: v for k, v in kw.items()
                                                      if _takes(self.deps.promote, k)})
            if id in self.swap_first and res.reason == STOPPED and not self.stop.is_set():
                self.state.update_if(db, id, "promoting", state="offloaded", step=7)  # at rest for the swap; its fill stays
                log.info("promote %s gives way to a swap", id)
                return
            self._after(db, id, "promote", res)
        except Exception as e:
            log.error("promote %s raised %s: %s", id, type(e).__name__, e)
            self._note_failure(self.clock(), f"promote {id[:8]} raised {type(e).__name__}: {e}", id=id)
            self._alert("promote_failed", id, reason=f"{type(e).__name__}: {e}")
            self._backoff(id, "promote", f"{type(e).__name__}")
        finally:
            if id in self.ahead_holding:
                self.ahead_holding.discard(id)
                self.ahead_slot.release()
            with self.mu:
                self.promote_running.discard(id)
                self.promote_started.pop(id, None)
                self.want_off.pop(id, None)
                self.watched.pop(id, None)
                self.page_fix.discard(id)
                self.reader_stub.pop(id, None)
                self.promote_dev.pop(id, None)
                self.paced.pop(id, None)
                self.reader_seen.pop(id, None)
                self.test_marked.pop(id, None)

    def _give_way(self, id) -> None:
        """Between two chunks: an unwatched download that is not a next episode hands the slot to one that waits
        (it resumes from its fill file once the slot is free again)."""
        if id not in self.ahead_holding or id in self.ahead_first or not self.ahead_first_n:
            return
        self.ahead_holding.discard(id)
        self.ahead_slot.release()
        log.info("promote %s gives way to a next episode", id)
        while not self.stop.is_set() and self.ahead_first_n and not self._urgent(id):
            self.stop.wait(1)
        while not self.stop.is_set() and not self._urgent(id):
            if self.ahead_slot.acquire(timeout=1):
                self.ahead_holding.add(id)
                self.ahead_idle.discard(id)
                with self.mu:
                    self.promote_started[id] = self.clock()  # the wait is not "stuck" (STUCK_AFTER)
                return

    def _ahead_no_room(self, cur) -> bool:
        """True when fetching the middle of this row would leave its disk with less than ahead_keep_free_gb free
        (at most 5% of the disk). Nothing is failed: the row stays offloaded and is asked again next pass."""
        try:
            found = self._find_disk(cur)
            if len(found) != 1:
                return False
            du = shutil.disk_usage(os.path.dirname(found[0]))
        except OSError:
            return False
        need = max(0, int(cur.get("size") or 0) - int(cur.get("head_len") or 0) - int(cur.get("tail_len") or 0))
        return du.free < need + min(self.cfg.ahead_keep_free_gb * 1e9, du.total // 20)

    def _strike_repaired(self, db, id):
        """A promote that rebuilt lost articles from the upload's PAR2 leaves it damaged: it is struck
        (by content, whichever indexer lists it) and the row forgets its NZB, so a later offload needs
        another release. The NZB is forgotten at once (a later demote cannot reuse the damaged upload);
        the strike is retried by every pass while it is not recorded."""
        try:
            from . import repair as par2_repair
            key = par2_repair.pending_strike(db, id)
            if key is None:
                return
            self.state.update_if(db, id, "whole", nzb_path=None)
            if self.deps.strike is None:
                return
            self.deps.strike([key])
            par2_repair.mark_struck(db, id)
            log.warning("%s: its upload was repaired from PAR2: struck, NZB forgotten", id)
        except Exception as e:  # noqa: BLE001  # the file is whole; only the strike waits
            log.warning("%s: strike of the repaired upload failed: %s", id, type(e).__name__)

    def _strike_pending(self, db):
        """The strikes of repaired uploads that did not go through at the promote's end."""
        try:
            from . import repair as par2_repair
            ids = par2_repair.pending_ids(db)
        except Exception as e:  # noqa: BLE001
            log.warning("pending strikes: %s", type(e).__name__)
            return
        for id in ids:
            self._strike_repaired(db, id)

    def _after(self, db, id, what, res):
        if not str(res.reason or "").startswith(BUSY_PREFIX):
            self.busy_since.pop(id, None)
        if res.ok:
            log.info("%s %s done: state=%s", what, id, res.state)
            self.fails.pop(id, None)
            needs.solved(self, f"{what}:{id}")
            if what == "promote":
                self._rebase_atime(db, id)  # promote read the whole file itself
                self._strike_repaired(db, id)
            if what == "promote" and id in self.flagged:  # its flag ends with its promote
                self.flagged.discard(id)
                self._kv_set(db, "flagged", sorted(self.flagged))
            return
        if str(res.reason or "").startswith(BUSY_PREFIX):
            # another worker holds this id's lock (a switch, a restore, a second promote): that is
            # busy, not a failure. No backoff, no failure count, no alert; the next pass asks again.
            log.info("%s %s skipped: another operation holds its lock", what, id)
            now = self.clock()
            first, last = self.busy_since.get(id, (now, now))
            if now - last > BUSY_GAP_S:  # not seen busy for a while: a new spell, not the old one
                first = now
            self.busy_since[id] = (first, now)
            if now - first >= BUSY_ALERT_S and (what + "_lock_held", str(id)) not in self.ops_alerted:
                self.ops_alerted.add((what + "_lock_held", str(id)))
                self._alert(what + "_lock_held", id, held_hours=round((now - first) / 3600, 1))
            return
        if res.reason == STOPPED:  # a deferral: no try, no backoff, no alert; the next start resumes it
            log.info("%s %s deferred: the runner is stopping (state=%s)", what, id, res.state)
            return
        if res.reason == UNDECIDED:  # no failure: what it read is kept, and this play's next wants would only ask the same again
            log.info("%s %s not finished: %s", what, id, res.reason)
            with self.mu:
                self.want_last[id] = self.clock() + HASH_GAVE_UP_RETRY
            return
        log.warning("%s %s not done: %s (state=%s)", what, id, res.reason, res.state)
        self._backoff(id, what, res.reason)
        if what == "promote" and res.reason == SHUFFLE_REASON:
            # the promote waits as long as another row's link holds L: someone must look
            self._once("l_shuffle", id)
        if res.state == "failed":
            self._note_failure(self.clock(), f"{what} {id[:8]} failed: {res.reason}", id=id,
                               worn=what == "promote" and res.reason in UNOBTAINABLE and res.reason != "chunk mismatch")
            self._alert(f"{what}_failed", id, reason=res.reason)
            t = self.test_marked.get(id, {})
            route = bool(t.get("route") or _test_route(id))  # taken now: the promote's marks are popped by the time a thread runs
            if what == "promote" and res.reason in UNOBTAINABLE and (t.get("unread") or _test_dead(id)
                                                                    or _test_unreadable(id)):
                # a test-dead stretch or a test-unreadable row only reads as gone: no release swap or lost flow
                if not route:
                    log.warning("promote %s: TEST row (test file); no switch, replace or lost flow", id)
                    return
                log.warning("promote %s: TEST route row (test file): the real switch or replace runs; no lost flow", id)
            if what == "promote" and res.reason in UNOBTAINABLE:
                # the exact remote copy cannot be had (a bad chunk on every copy, a remote that
                # stays short, a remote that cannot be read): if someone is watching, move them
                # onto the next best copy (the planned substitute, else a live search) before
                # the viewer reaches the bad spot; any other outcome falls through to the
                # lost-file flow
                why = UNOBTAINABLE[res.reason]
                if self._auto_switch(id, "promote " + res.reason, from_promote=True) == "switched":
                    self.restore_tried.add(id)  # the row is retired: nothing left to restore
                    return
                if self._replace_on() and self._replace_due(db, id):
                    # nobody is watching (or nothing was found for them): a verified release is
                    # swapped in, in its own thread; when none qualifies the lost flow runs
                    def replace_or_lost():
                        if not self._replace_one(id, why):
                            if route:
                                log.warning("promote %s: TEST route row: no replacement taken; no lost flow", id)
                                return
                            self._lost(self._open(), id, res, why)
                    self._spawn(replace_or_lost)
                    return
                if route:
                    log.warning("promote %s: TEST route row: no replacement taken; no lost flow", id)
                    return
                self._lost(db, id, res, why)

    def _lost(self, db, id, res, why):
        """The exact copy cannot be had and no replacement was taken: the lost-file flow."""
        rd = self.redownloader()
        has_path = self._has_restore_path(db, id)
        if (res.reason == "remote permanently short" and self.cfg.auto_restore and has_path
                and self.deps.restore is not None and id not in self.restore_tried):
            # its promote_short_remote event starts the auto restore this pass: a
            # nightly re-download of the same row as well would fetch it twice
            log.info("%s: left to the auto restore, not marked lost", id)
        elif rd is not None and getattr(rd, "enabled", True):
            # the lost flow confirms the copy, restores from the restore path when there is
            # one, and deletes the arr's file only for a replacement the arr offers
            rd.mark_lost(db, id, "a", why)
            if self._asked_for(id):
                rd.asked(db, id)
        elif (self.cfg.auto_restore and self.deps.restore is not None
                and id not in self.restore_tried and has_path):
            self._auto_restore(id, "promote " + res.reason)
        elif rd is not None:
            rd.mark_lost(db, id, "a", why)
        else:
            self._once("lost_file", id, reason=why)
        if id in self.flagged:
            self.flagged.discard(id)
            self._kv_set(db, "flagged", sorted(self.flagged))

    def _spawn_demote_worker(self):
        with self.demote_cv:
            n = min(self.cfg.demote_concurrency, len(self.demote_todo)) - self.demote_workers
            self.demote_workers += max(0, n)
            self.demote_cv.notify_all()
        for i in range(max(0, n)):
            try:
                self._spawn(self._demote_worker)
            except BaseException:  # no thread: a worker counted and never started is one fewer for good
                with self.demote_cv:
                    self.demote_workers -= n - i
                raise

    def _reserved(self, skip=None, before=None) -> int:
        """Bytes of the demotes started and not yet ended (their own count in n["bytes"] only at the end).
        before: only those admitted before this id."""
        with self.mu:
            tot = 0
            for k, v in self.demote_reserved.items():
                if k == before:
                    break
                if k != skip:
                    tot += v
            return tot

    def _demote_key(self, disk):
        """What a demote of the disk path reads from, taken once at plan time: the array disk's
        prefix from TIERING_PATH_MAP (no stat: a stat can spin a disk up), else the file's
        st_dev; "?" when unknown."""
        if self.cfg.demote_concurrency <= 1:
            return 0  # one worker: no two can meet
        try:
            for _share, d in self.cfg.path_map:
                if paths._under(os.path.normpath(str(disk)), d):
                    # the disk root, so /mnt/disk1/Movies and /mnt/disk1/TV share a key
                    # only /mnt/<disk> prefixes are grouped by disk; any other prefix is its own key
                    # (two prefixes of one disk outside /mnt would overlap: map the disk root there)
                    return "/".join(d.split("/")[:3]) if d.startswith("/mnt/") else d
            if self.cfg.path_map:
                return "?"
            dn = os.path.dirname(str(disk))
            if dn not in self._dev_cache:  # one stat per directory, kept across passes
                self._dev_cache[dn] = os.stat(dn).st_dev
            return self._dev_cache[dn]
        except (OSError, TypeError, ValueError):
            return "?"

    def _kv_set_copy(self, db, key, d):
        with self.kv_mu:  # snapshot and write are one step: an older snapshot never lands after a newer one
            with self.mu:
                snap = dict(d)  # other workers change it
            self._kv_set(db, key, snap)

    def _demote_take(self):
        """The first queued id whose disk has a free demote slot (TIERING_DEMOTE_PER_DISK), as (id, disk key) with the slot
        taken; waits while every queued disk is busy; None when the queue is empty or stopped."""
        while not self.stop.is_set():
            with self.mu:
                now = self.clock()  # a row held for its search leaves the line: a later pass lists it again
                self.demote_todo = deque(i for i in self.demote_todo if not self._search_held(i, now))
                ids = list(self.demote_todo)
            if not ids:
                return None
            with self.mu:
                keys = {i: self.disk_key.get(i, "?") for i in ids}
            with self.demote_cv:
                if self.req_registering:
                    self.demote_cv.wait(1.0)
                    continue
                if self.demote_busy and os.getloadavg()[0] > (os.cpu_count() or 1):
                    self.demote_cv.wait(5.0)  # a loaded server: no second demote beside the running one
                    continue
                seen_all = True
                for id in self.demote_todo:
                    if id not in keys:
                        seen_all = False  # queued meanwhile: look again with its key
                        break
                    if id not in self.demote_taken and self.demote_busy.get(keys[id], 0) < (1 if keys[id] == "?" else self.cfg.demote_per_disk):  # "?" = unknown disk: stays one
                        self.demote_todo.remove(id)
                        self.demote_busy[keys[id]] = self.demote_busy.get(keys[id], 0) + 1
                        self.demote_taken.add(id)
                        return id, keys[id]
                if seen_all and self.demote_todo:
                    self.demote_cv.wait(1.0)
        return None

    def _note_par2_miss(self, db, id, q, bad, now, size, mtime_ns) -> bool:
        """Only an answer about the file and its NZB is remembered; a PAR2 not fetched or unreadable,
        a post that cannot be placed and a check switched off are tonight's trouble."""
        why = str((bad.get("hash") or {}).get("why") or "")
        if list(q.reasons) == ["par2_unproven"] and "provider" not in why \
                and not (bad.get("hash") or {}).get("partial") and why.startswith(
                ("ambiguous", "no match:", "no match, not a stored", "par2 mismatch", "par2 not fetched: no par2")):
            with self.mu:
                self.par2_miss[str(id)] = [now, size, mtime_ns, PAR2_PROOF]
            self._kv_set_copy(db, "par2_miss", self.par2_miss)
            return True
        return False

    def _note_nzb_miss(self, db, id, row, q, bad, now, at=None) -> bool:
        # every listing was read and struck (for a week too): asking again sooner spends searches on them
        # (or too few identical uploads of a file that goes only with them: nothing to replace)
        all_bad = list(q.reasons) == ["few_identical_copies"] or (
            list(q.reasons) == ["nzb_bad"] and (bad.get("nzb") or {}).get("partial") is False)
        if not (all_bad or list(q.reasons) == ["no_exact_nzb"]):
            return False
        if not all_bad and self._replace_on() and row.get("kind") != "movie" and night_start(now, self.cfg.window) is None:
            return False  # a replacement keeps its hours: nothing recorded, the window's turn finds it again
        with self.mu:
            self.nzb_miss[str(id)] = at or now  # the 7 days count from the last real search
        self._kv_set_copy(db, "nzb_miss", self.nzb_miss)
        if not all_bad and self._replace_on() and row.get("kind") != "movie":
            # shortcut: whole movies wait (Penn 2026-12-28), until every format can be offloaded
            # no exact NZB: a release of the same cut and quality may be had, and
            # the local file stays in a hold until it is proven
            self._spawn(lambda: self._replace_one(id, "no_exact_nzb"))
        return True

    def _exact_admit(self, dcands, now):
        """The class gate also lets whole movies the report does not call as-is reach the live check (judged by the
        same search, NZB and proof as any file): EXACT_NIGHTLY a night, largest first, kept with the night. One that
        was judged and refused waits out its 7 days (_nzb_missed); one whose class is closed is passed over. None
        while a search site is at 15 % of its budget or less."""
        cg = self.classgate
        n = self._tonight(now)
        try:
            room = self.deps.room is None or bool(self.deps.room())
        except Exception:  # noqa: BLE001  # budget unknown: none admitted
            room = False
        ids = n.setdefault("exact", []) if n is not None else []
        if room and len(ids) < EXACT_NIGHTLY:
            have = set(ids)
            new = sorted((r for r in dcands if r.get("kind") == "movie" and r["state"] == "whole" and r["id"] not in have
                          and r["id"] not in (cg.movies or ()) and r["id"] not in self.req_active and not cg.is_test(r["id"])
                          and not self._nzb_missed(r["id"], now) and not cg.closed(r)), key=lambda r: -int(r.get("size") or 0))
            ids.extend(r["id"] for r in new[:EXACT_NIGHTLY - len(ids)])
            if new:
                with self.mu:
                    self._save_night()
        cg.extra = set(ids) if room else set()

    def _exact_names(self, row) -> list:
        """The names an admitted movie whose own has no release group may have been released under (at most
        EXACT_NAMES, each with a group), best first: the movie file's own record, Radarr's import event of this file, a
        kept .torrent of exactly its size; then, only with a fitting title and year, the name before a rename and a grab
        of about its size. Computed on demand and kept in memory; nothing is written to the row."""
        from . import qualify as Q
        if not self.classgate or row.get("kind") != "movie" or row["id"] not in self.classgate.extra \
                or Q._has_group(Q.release_name_of(row)):
            return []
        hit = self.exact_names.get(row["id"])
        if hit is None or self.clock() - hit[0] > EXACT_NAME_TTL:
            ident, names, done = Q.identity(row), [], True
            try:
                first, later = self._history_names(row)
            except Exception as e:  # noqa: BLE001  # an arr in trouble: asked again soon, the row goes on unnamed
                log.info("release name lookup failed: %s", type(e).__name__)
                first, later, done = [], [], False
            try:
                mid = self._torrent_names(row)
            except Exception as e:  # noqa: BLE001
                log.info("release name lookup failed: %s", type(e).__name__)
                mid, done = [], False
            bound = (*first, *mid)  # this very file's (its record, its import, a torrent of exactly its size): a year or title off drops none
            for c in (*bound, *later):
                if c not in names and Q._has_group(c) and (c in bound or Q._matches(c, ident, strict=True)):
                    names.append(c)
            hit = (self.clock(), names[:EXACT_NAMES])
            if done:
                self.exact_names[row["id"]] = hit
        return hit[1]

    def _exact_row(self, row):
        names = self._exact_names(row)
        return {**row, "release_name": names[0]} if names else row

    def _qualify_named(self, row, extra):
        """qualify(row + extra), under each name of an admitted movie in turn while it finds no exact copy
        (no_exact_nzb only): the next name gets its turn the same night instead of a 7-day miss."""
        names = self._exact_names(row) or [None]
        for name in names:
            q = self.deps.qualify({**row, **({"release_name": name} if name else {}), **extra})
            if q.ok or list(q.reasons) != ["no_exact_nzb"] or self.stop.is_set():
                break
        return q

    def _history_names(self, row):
        """(names before the torrents', names after them) from the arr: the file record's own sceneName and
        originalFilePath, and from one history call the import event of this very file (by file id where the event
        says one, else by base name); then the names before a rename and the grabs of about its size."""
        from .register import clean_path
        arrs = self.deps.arrs() if self.deps.arrs else None
        if arrs is None or not arrs.radarrs:
            return [], []
        with self.exact_mu:
            if self.clock() - self.arr_index[0] > EXACT_NAME_TTL:
                idx = {}
                for i, c in enumerate(arrs.radarrs):
                    for m in c.get("/api/v3/movie") or []:
                        f = m.get("movieFile") if isinstance(m, dict) else None
                        if f and f.get("path"):
                            idx[arrs._local(f["path"])] = (i, m["id"], f.get("id"), f.get("sceneName"), f.get("originalFilePath"))
                self.arr_index = (self.clock(), idx)
            hit = self.arr_index[1].get(clean_path(str(row["lib_path"])))
        if hit is None:
            return [], []
        from . import qualify as Q
        ident, orig = Q.identity(row), str(hit[4] or "").replace("\\", "/")
        own = [str(hit[3] or ""), *((os.path.splitext(os.path.basename(orig))[0], os.path.basename(os.path.dirname(orig))) if orig else ())]
        own = [c for c in own if Q._has_group(c)]
        if good := [c for c in own if Q._matches(c, ident, strict=True)]:
            return good, []  # the file record itself says it: no history call
        base, size = os.path.basename(str(row["lib_path"])), int(row.get("size") or 0)
        ev = [e for e in arrs.radarrs[hit[0]].get("/api/v3/history/movie", movieId=hit[1]) or [] if isinstance(e, dict)]
        kind = lambda e: str(e.get("eventType") or "").lower()  # noqa: E731
        data = lambda e: e["data"] if isinstance(e.get("data"), dict) else {}  # noqa: E731
        mine = lambda e: data(e).get("fileId") in (None, "") or str(data(e)["fileId"]) == str(hit[2])  # noqa: E731
        by_id = [e for e in ev if kind(e) in ("downloadfolderimported", "moviefolderimported")
                 and data(e).get("fileId") not in (None, "") and str(data(e)["fileId"]) == str(hit[2])]
        by_base = [e for e in ev if kind(e) in ("downloadfolderimported", "moviefolderimported")
                   and data(e).get("fileId") in (None, "") and os.path.basename(str(data(e).get("importedPath") or "")) == base]
        first = own + [str(e["sourceTitle"]) for e in by_id + by_base if e.get("sourceTitle")]
        before = []  # a rename's old name: its file stem, then its folder
        for e in ev:
            if kind(e) == "moviefilerenamed" and mine(e):
                src = str(data(e).get("sourceRelativePath") or data(e).get("sourcePath") or "").replace("\\", "/")
                before += [os.path.splitext(os.path.basename(src))[0], os.path.basename(os.path.dirname(src))] if src else []
        grabs = sorted((abs(int(data(e)["size"]) / size - 1), str(e["sourceTitle"])) for e in ev
                       if kind(e) == "grabbed" and e.get("sourceTitle") and str(data(e).get("size") or "").isdigit() and size
                       and .98 <= int(data(e)["size"]) / size <= 1.15)
        return first, before + [t for _, t in grabs]

    def _torrent_names(self, row):
        with self.exact_mu:
            if self.clock() - self.tor_index[0] > EXACT_NAME_TTL:
                cfg = torrent.load_cfg() or torrent.Cfg()
                idx: dict = {}
                for d in (cfg.torrent_dir, TWIN_TORRENTS):  # the kept twins, and the reach scan's copies
                    for size, names in torrent.kept_names(d).items():
                        idx.setdefault(size, []).extend(n for n in names if n not in idx.get(size, ()))
                try:
                    with open(SIZE_NAMES) as f:
                        for v in json.load(f).values():
                            idx.setdefault(v["size"], []).extend(n for n in v["names"] if n not in idx.get(v["size"], ()))
                except FileNotFoundError:
                    pass
                except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                    log.info("release names by size not read: %s", type(e).__name__)
                self.tor_index = (self.clock(), idx)
            return list(self.tor_index[1].get(int(row.get("size") or 0), ()))

    def _par2_missed(self, id, sig, now) -> bool:
        miss = self.par2_miss.get(str(id))  # as _demote_inner asks, with the file's own size and mtime
        return miss is not None and not self.cfg.qualify_full_read and now < miss[0] + PAR2_MISS_DAYS * DAY \
            and miss[1:] == [*sig, PAR2_PROOF]

    def _nzb_missed(self, id, now) -> bool:
        miss = self.nzb_miss.get(str(id))
        return miss is not None and now < miss + NZB_MISS_DAYS * DAY and str(id) not in torrent.OFFLOAD_IDS

    # ---- look-ahead: qualify's nzb step for the files in line, before their turn (and in the daily break)

    def _ahead_forever(self):
        while not self.stop.is_set():
            try:
                self._ahead_batch()
            except Exception as e:  # noqa: BLE001  # never the demotes' trouble
                log.warning("look-ahead failed: %s", type(e).__name__)
                self.ahead_hold = self.clock() + 300.0
            self.stop.wait(60.0)

    def _ahead_busy(self) -> bool:
        """A promote, restore, replacement or swap is on the search sites and NNTP: it goes first."""
        with self.mu:
            if self.promote_todo or self.promote_running or self.restore_running or self.replacing \
                    or self.switching or self._lost_running:
                return True
        return self._break_busy()

    def _ahead_row(self, db, id, now):
        """(row, [size, mtime_ns]) when its nzb step is still to do ahead: the file is one the demote would take
        (the checks it makes before qualify) and has no fresh verdict for its size and mtime."""
        disk = self.disk.get(id)
        if disk is None or id in self.demote_taken or id in self.demote_running or self.ahead_retry.get(id, 0.0) > now \
                or self._nzb_missed(id, now):
            return None
        row = self.state.get(db, id)
        if row is None or row["state"] != "whole" or not self._may_demote(row) or self._wanted(row):
            return None
        try:
            ls = os.lstat(disk)
        except OSError:
            return None
        sig = [ls.st_size, ls.st_mtime_ns]
        v = self.nzb_ahead.get(str(id))
        if os.path.islink(disk) or ls.st_nlink != 1 or self.damaged.get(str(id)) == sig or self._par2_missed(id, sig, now) \
                or (v and v[:2] == sig and now - v[2] < AHEAD_TTL):
            return None
        if self.deps.gate(disk) != "free" or self._grab_pending(row):  # asked again after a delay, not every batch
            self.ahead_retry[id] = now + UNSURE_RETRY
            return None
        return row, sig

    def _ahead_batch(self):
        """The nzb step (search, NZB into the store, our STAT of its articles; nothing of the file is read,
        nothing imported, no row changed) for the next files, one at a time. A refusal is recorded as the
        demote records it, so it is not searched twice; a good or unsure answer only warms the saved
        search answers and the NZB store the demote's own step then finds. Ends on a hold or a stop."""
        db, n, seen, last = self._open(), collections.Counter(), set(), self.clock()
        pending, streak = [], 0  # refusals for missing articles are recorded only once something else follows them
        try:
            while not self.stop.is_set():
                now = self.clock()
                if now < self.ahead_hold or now < self.night.get("indexers_hold", 0.0):
                    break
                if self._ahead_busy():
                    self.stop.wait(5.0)
                    continue
                with self.mu:
                    ids = [i for i in self.ahead_ids if i not in seen]
                pick = next(((i, *r) for i in ids if (r := self._ahead_row(db, i, now)) is not None), None)
                if pick is None:
                    break
                seen.add(pick[0])
                label = self._ahead_one(db, *pick, now, pending)
                if label == "missing":
                    streak += 1
                    if streak >= AHEAD_BRAKE:
                        log.warning("look-ahead: %d refusals in a row for missing articles: held for an hour, none recorded", streak)
                        pending.clear()
                        self.ahead_hold = now + 3600.0
                        break
                    continue
                streak = 0
                if k := self._ahead_flush(db, pending):
                    n["refused"] += k
                n[label] += 1
                if self.clock() - last >= 3600:
                    log.info("look-ahead: %s", ", ".join(f"{k} {v}" for k, v in sorted(n.items())))
                    n.clear()
                    last = self.clock()
        finally:
            if k := self._ahead_flush(db, pending):
                n["refused"] += k
            if +n:
                log.info("look-ahead: %s", ", ".join(f"{k} {v}" for k, v in sorted(n.items())))

    def _ahead_flush(self, db, pending) -> int:
        done = [self._ahead_record(db, *p) for p in pending]
        pending.clear()
        return sum(1 for d in done if d)

    def _ahead_one(self, db, id, row, sig, now, pending=None) -> str:
        """ready, refused, unsure or taken. A refusal is recorded by the demote's own code (_note_par2_miss,
        _note_nzb_miss); a no_exact_nzb that would start a replacement is only kept (see _demote_inner)."""
        try:
            q = self._qualify_named(row, {"lib_path": self.disk[id], "ahead": True,
                                          "season_wait": self.season_waiting[(str(row.get("tvdb_id")), row.get("season"))]})
        except Exception as e:  # noqa: BLE001  # a site or provider in trouble: not asked again at once
            log.warning("look-ahead: qualify failed: %s", type(e).__name__)
            self.ahead_hold = now + 300.0
            self.ahead_retry[id] = now + UNSURE_RETRY
            return "unsure"
        cur = self.state.get(db, id)
        if id in self.demote_taken or id in self.demote_running or cur is None or cur["state"] != "whole":
            return "taken"  # a demote has the file meanwhile: its own step records what it finds
        reasons = list(q.reasons)
        bad = {k: v for k, v in (getattr(q, "steps", None) or {}).items() if isinstance(v, dict) and not v.get("ok", True)}
        torrent_may = reasons == ["no_exact_nzb"] and ((cfg := torrent.load_cfg()) and cfg.offload or id in torrent.OFFLOAD_IDS)
        # a replacement is the demote's turn, never the look-ahead's: the refusal is kept, the demote records it
        held = reasons == ["no_exact_nzb"] and self._replace_on() and row.get("kind") != "movie"
        if q.ok or torrent_may or held:  # a torrent copy is the demote's own step to find
            with self.mu:
                self.nzb_ahead = {k: v for k, v in self.nzb_ahead.items() if now - v[2] < AHEAD_TTL}
                self.nzb_ahead[str(id)] = [*sig, now] + (["refused"] if held else [])
            self._kv_set_copy(db, "nzb_ahead", self.nzb_ahead)
            return "ready" if q.ok else "unsure"
        if pending is not None and reasons in (["nzb_bad"], ["no_exact_nzb"]) \
                and "missing_segments_primary" in ((bad.get("nzb") or {}).get("struck_why") or ()):
            pending.append((id, row, q, bad, now, sig))  # recorded when something else follows (see _ahead_batch)
            return "missing"
        if self._ahead_record(db, id, row, q, bad, now, sig):
            return "refused"
        self.ahead_retry[id] = now + UNSURE_RETRY  # unsure or an error: nothing recorded
        if any(str(r).endswith("_unsure") for r in reasons) and not (reasons == ["nzb_unsure"] and self._budget_only(q)):
            self.ahead_hold = now + max(300.0, min(UNSURE_RETRY, getattr(q, "back_in", None) or UNSURE_RETRY))
        return "unsure"

    def _ahead_record(self, db, id, row, q, bad, now, sig) -> bool:
        if self._note_par2_miss(db, id, q, bad, now, *sig) | self._note_nzb_miss(db, id, row, q, bad, now):
            self.state.log_event(db, id, "qualify_failed", {"reasons": list(q.reasons), "steps": bad})
            return True
        return False

    def _over_cap(self, db, id, now, size) -> str:
        """With several workers: "skip" when the row does not fit under the night's cap even alone
        (counts as tried, as _demote_inner does), "wait" when it fits only without the demotes
        already started (not tried: it may fit once one ends), else ""."""
        if self.cfg.demote_concurrency <= 1:
            return ""  # _demote_inner asks, as ever
        n = self._tonight(now, id)
        row = self.state.get(db, id)
        if n is None or row is None or row["state"] not in ("whole", "offloading") \
                or not self._may_demote(row) or row.get("rating_key") in self.desired_rks:
            return ""
        if n["bytes"] + self._reserved() + size <= self.cfg.demote_bytes_per_night:
            return ""
        if n["bytes"] + size <= self.cfg.demote_bytes_per_night:
            return "wait"
        with self.mu:
            self.resume_ok.discard(id)
            if id not in n.setdefault("tried", []):
                n["tried"].append(id)
            self._save_night()
        log.info("demote %s skipped: would pass the night's cap", id)
        return "skip"

    def _wait_reserved_end(self) -> bool:
        """Wait until one of the demotes now started has ended; False at once when none is."""
        with self.demote_cv:
            snap = set(self.demote_reserved)
            if not snap:
                return False
            while snap <= set(self.demote_reserved) and not self.stop.is_set():
                self.demote_cv.wait(1.0)
            return True

    def _requeue(self, id):
        with self.demote_cv:
            if id not in self.demote_todo:
                self.demote_todo.appendleft(id)

    def _demote_worker(self):
        try:
            db = self._open()
            while True:
                took = self._demote_take()
                if took is None:
                    return
                id, key = took
                reserved = False
                try:
                    while True:
                        if self.stop.is_set():
                            self._requeue(id)  # a wait ended by stop must not start a demote
                            return
                        self._yield_to_watched()
                        now = self.clock()
                        skip = ""
                        with self._start_mu:  # the cap check and the reservation are one step
                            block = self._demote_block(now, req=id in self.req_active, key=key)
                            if not block:
                                size = int((self.state.get(db, id) or {}).get("size") or 0)
                                skip = self._over_cap(db, id, now, size)
                                if not skip:
                                    with self.mu:
                                        self.demote_reserved[id] = size
                                    reserved = True
                        # others' reservations alone hold it: wait for one to end, then ask again
                        # a "wait" is asked again even if none is left (it ended meanwhile): the row fits alone
                        if skip == "wait":
                            self._wait_reserved_end()
                            continue
                        if block.startswith("the night's byte cap") and self._wait_reserved_end():
                            continue
                        break
                    if block:
                        log.info("demotes stopped: %s", block)
                        self._requeue(id)  # the id it took is still to do
                        return
                    if skip:
                        continue
                    if self.cfg.demote_concurrency > 1:  # wave tests read these to prove one demote per disk
                        log.info("demote worker took %s (disk key %s)", id, key)
                    if id in self.req_active:
                        self._req_set(self.req_active[id], id, "running")
                    try:
                        self._demote_one(db, id, now)
                    finally:
                        if self.cfg.demote_concurrency > 1:
                            log.info("demote worker done %s", id)
                        with self.demote_cv:
                            self.demote_reserved.pop(id, None)
                            self.demote_cv.notify_all()
                        self._req_end(db, id)
                except Exception:
                    if not reserved:
                        self._requeue(id)
                    raise
                finally:
                    with self.demote_cv:
                        self.demote_taken.discard(id)
                        if self.demote_busy.get(key, 0) <= 1:
                            self.demote_busy.pop(key, None)
                        else:
                            self.demote_busy[key] -= 1
                        self.demote_cv.notify_all()
        except Exception as e:
            log.error("demote worker raised %s: %s", type(e).__name__, e)
        finally:
            with self.demote_cv:
                self.demote_workers -= 1
                self.demote_cv.notify_all()

    def _req_end(self, db, id):
        """A requested row's demote is over: offloaded is done, a whole row not tried again is queued
        again (a stop or a cap that fits it alone), anything else failed."""
        name = self.req_active.get(id)
        if name is None:
            return
        row = self.state.get(db, id) or {}
        if row.get("state") == "offloaded":
            self._req_set(name, id, "done")
        elif row.get("state") in ("whole", "offloading") and id not in self.req_night["tried"]:
            self._req_set(name, id, "queued", "to be tried again")
        else:
            self._req_set(name, id, "failed", "a viewer wants it local" if row.get("rating_key") in self.desired_rks
                          else "not offloaded; the service log has the reason under this id")

    def _demote_one(self, db, id, now):
        with self.mu:
            self.reading.add(id)
        try:
            self._demote_inner(db, id, now)
        finally:
            ops.prescan_drop(id)  # unused or refused: its taps leave nothing beside the stub
            with self.mu:
                self.reading.discard(id)
                read = id in self.own_read
                self.own_read.discard(id)
            if read:
                self._rebase_atime(db, id)  # qualify read the whole file itself

    def _budget_only(self, q) -> bool:
        """Unsure only because of spent budgets (a reserve included) while some site has room: that row
        waits, the other rows meet the site that has room."""
        return bool(getattr(q, "budget_only", False)) and (self.deps.room is None or bool(self.deps.room()))

    def _retry_unsure(self, n, id, q, now):
        """The indexers could not answer for the row's NZB (an error, a 429, a spent budget),
        or AltMount did not answer the import (import_unsure): not the row's trouble, so it
        is tried again UNSURE_RETRY later tonight, up to UNSURE_TRIES qualifies a night, not
        a whole night later. Only those two steps, and one more, once a night: a restore search that
        took too long (its kept mark of a finished check is there by the retry, so the second read of
        the whole file ends with a pass; the other later steps' unsure reads the file again for
        nothing, and their next try is the next night). A grab_failed counts the row's own failed nights, which a second try
        the same night would inflate. An AltMount that still does not answer on the last
        try alerts, once a night."""
        steps = getattr(q, "steps", None) or {}
        reasons = list(q.reasons)
        if n is None:
            return
        now = max(now, self.clock())  # the qualify may have taken minutes since the caller's now
        # an indexer that said when it answers again (a 429) ends the wait then, not a full delay later
        # (never under 5 min: a site that says "5 s" each time would use up the row's tries at once)
        wait = max(300.0, min(UNSURE_RETRY, getattr(q, "back_in", None) or UNSURE_RETRY))
        rwhy = str((steps.get("restore") or {}).get("why") or "")
        if reasons == ["restore_check_unsure"] and rwhy.startswith("indexers"):
            # the indexers could not answer after the NZB was found: no retry (the row stays
            # tried), but no other candidate is started for a while either
            with self.mu:
                n["indexers_hold"] = now + wait
                self._save_night()
            log.info("demotes that need a search paused %d min: the indexers could not answer (%s)", wait // 60, rwhy)
            return
        # grab_failed counts the row's own failed nights; grab_cap (qualify fetched its last
        # NZB with listings left) is the row's own too: the next night, not the indexers' hold
        if reasons == ["nzb_unsure"] and (steps.get("nzb") or {}).get("why") not in (
                "grab_failed", "grab_cap"):
            who, why = "indexers", (steps.get("nzb") or {}).get("why") or "partial search"
        elif reasons == ["import_unsure"]:
            who, why = "AltMount", (steps.get("import") or {}).get("error") or "no answer"
        elif reasons == ["restore_check_unsure"] and rwhy == "restore search slow":
            who, why = "restore search", rwhy
        else:
            return
        with self.mu:
            start, tries, _ = self.unsure_retry.get(id, (n["start"], 0, 0.0))
            tries = (tries if start == n["start"] else 0) + 1
            last = tries >= (2 if who == "restore search" else UNSURE_TRIES)  # that one: a single retry a night
            if who == "indexers" and not self._budget_only(q):  # the others that search would meet the same indexers: wait out the retry delay
                n["indexers_hold"] = now + wait
                self._save_night()
            if last:
                self.unsure_retry[id] = (n["start"], tries, 0.0)
            else:
                self.unsure_retry[id] = (n["start"], tries, now + (wait if who == "indexers" else UNSURE_RETRY))
                if id in n.get("tried", []):
                    n["tried"].remove(id)
                    self._save_night()
        if last:  # stays tried: the next night tries it again
            if who == "AltMount":
                self._once("altmount_unreachable", f"night {n['start']}", tries=tries, error=why)
            return
        if who == "restore search":
            log.info("demote %s: restore search cut; once more in %d min, when its check has ended", id, UNSURE_RETRY // 60)
            return
        log.info("demote %s: %s could not answer (%s); trying again in %d min (try %d of %d tonight)",
                 id, who, why, (wait if who == "indexers" else UNSURE_RETRY) // 60, tries + 1, UNSURE_TRIES)

    def _grab_pending(self, row, fresh=False) -> bool:
        """The arr has a grab or an import queued for the item (an upgrade on its way: the file
        about to replace L would be offloaded for nothing, and the import would meet a stub).
        An arr that does not answer counts as pending: not tonight. No arr set: not pending.
        One read of the arrs' queues serves every candidate for GRAB_QUEUE_CACHE seconds (a hung
        arr costs one timeout, not one per candidate); `fresh` reads again."""
        arrs = self._arrs()
        if arrs is None:
            return False
        if hasattr(arrs, "queued_keys"):
            key = self._row_key(row)
            if key is None:
                return False
            now = self.clock()
            c = getattr(self, "_queued_cache", None)
            if fresh or c is None or now - c[0] >= (
                    GRAB_QUEUE_FAIL_CACHE if c[1] is None else GRAB_QUEUE_CACHE):
                try:
                    ks = set(arrs.queued_keys())
                except Exception as e:  # noqa: BLE001
                    log.warning("the arr queue could not be read (%s): no demote until it can",
                                type(e).__name__)
                    ks = None
                # stamped after the read: a hung arr's timeout is not part of the cache's age
                c = self._queued_cache = (self.clock(), ks)
            return True if c[1] is None else key in c[1]
        if not hasattr(arrs, "locate"):
            return False
        try:
            loc = arrs.locate(row)
        except Exception as e:  # noqa: BLE001
            log.warning("%s: the arr did not answer for its queue (%s)", row.get("id"), type(e).__name__)
            return True
        return bool(loc and loc.get("queued"))

    def _before_link(self, db, id) -> bool:
        """After a demote raised: True only when the row proves nothing was linked or punched
        (whole, or offloading below the link step with no stub at its stub_path)."""
        try:
            row = self.state.get(db, id)
        except Exception:  # noqa: BLE001  # cannot tell: the night stops
            return False
        if row is None:
            return False
        if row["state"] == "whole":
            return True
        stub = row.get("stub_path")
        return (row["state"] == "offloading" and int(row.get("step") or 0) < LINK_STEP
                and bool(stub) and not os.path.lexists(stub))

    def _untry(self, n, id):
        """A demote the stop cut short is not tonight's try: the next start takes it again."""
        with self.mu:
            if id in n.get("tried", []):
                n["tried"].remove(id)
            self._save_night()

    def _wanted(self, row) -> bool:
        """A viewer wants the row local. Not so for a requested row a test holds: our own test plays keep it
        in the wanted list, so only a live session on it still counts."""
        rk = row.get("rating_key")
        if rk not in self.desired_rks:
            return False
        return not (row.get("id") in self.req_active and _test_hold(row.get("id")) and str(rk) not in self.live_rks)

    def _demote_inner(self, db, id, now):
        cfg, st = self.cfg, self.state
        n = self._tonight(now, id)
        row = st.get(db, id)
        if row is None or row["state"] not in ("whole", "offloading"):
            return
        if not self._may_demote(row):
            return  # not on the TIERING_ONLY_PATHS allowlist; nothing remote runs
        with self.mu:
            self.resume_ok.discard(id)
            if id not in n.setdefault("tried", []):
                n["tried"].append(id)
            self._save_night()
        if self._wanted(row):
            return
        size = int(row.get("size") or 0)
        resume = row["state"] == "offloading"
        disk = self.disk.get(id)
        if disk is None:
            log.info("demote %s skipped: no single disk path", id)
            return
        if n["bytes"] + size + self._reserved(before=id) > cfg.demote_bytes_per_night:
            log.info("demote %s skipped: would pass the night's cap", id)
            if n["bytes"] + size <= cfg.demote_bytes_per_night:  # fits alone: not tried, a later pass may run it
                with self.mu:
                    if id in n["tried"]:
                        n["tried"].remove(id)
                    self._save_night()
            return
        head_frac = None
        read = 0  # bytes qualify's whole-upload read already counted against the night's cap
        if not resume:
            from . import shortstart
            short = bool(cfg.short_start_s) and row.get("kind") == "movie" and id not in self.req_active \
                and not shortstart.unquiet(db, row.get("rating_key"), now)
            head_frac, why = self._head_frac(row, short)
            if head_frac is None:
                log.info("demote %s skipped: %s", id, why)
                return
            try:
                ls = os.lstat(disk)
            except OSError as e:
                log.warning("demote %s skipped: cannot stat L (%s)", id, type(e).__name__)
                return
            if os.path.islink(disk) or ls.st_nlink != 1:
                if not os.path.islink(disk):
                    self.two_names.add(id)  # wanted for offload, held back by a second name: seededout frees it
                log.info("demote %s skipped: L is a symlink or has other hardlinks", id)
                return
            self.two_names.discard(id)
            why = self.deps.rebuild_blockers(disk) if self.deps.rebuild_blockers else None
            if why:
                # offloaded, a lost stretch of it could not be rebuilt seamlessly: it stays local
                log.info("demote %s skipped: not rebuildable: %s", id, why)
                if self.stop.is_set():  # a stop ended its walk: not a try tonight
                    self._untry(n, id)
                return
            seen = self.damaged.get(str(id))
            if seen is not None:
                if seen == [ls.st_size, ls.st_mtime_ns]:
                    # the same damaged file: reading 20 GB again every night proves nothing
                    log.info("demote %s skipped: L is damaged (alerted), waits for a new file", id)
                    return
                with self.mu:  # L was replaced: qualify it afresh
                    self.damaged.pop(str(id), None)
                self._kv_set_copy(db, "local_damaged", self.damaged)
            g = self.deps.gate(disk)
            if g != "free":
                log.info("demote %s skipped: glacier gate says %s", id, g)
                return
            if self._grab_pending(row):
                log.info("demote %s skipped: the arr has a grab or an import queued for it", id)
                return
            if self._nzb_missed(id, now):
                # a complete search found no exact NZB: searching again every night spends the
                # indexers' searches for the same answer
                miss = self.nzb_miss[str(id)]
                log.info("demote %s skipped: no exact NZB found %.1f days ago, searched again after %d days",
                         id, (now - miss) / DAY, NZB_MISS_DAYS)
                return
            miss = self.restore_miss.get(str(id))
            if miss is not None and now < miss + RESTORE_MISS_DAYS * DAY:
                log.info("demote %s skipped: no restore path found %.1f days ago, searched again after %d days",
                         id, (now - miss) / DAY, RESTORE_MISS_DAYS)
                return
            miss = self.par2_miss.get(str(id))
            # only for the same file, and not once the full read is on: that proves what the PAR2 cannot
            if miss is not None and not cfg.qualify_full_read and miss[1:] == [ls.st_size, ls.st_mtime_ns, PAR2_PROOF] \
                    and now < miss[0] + PAR2_MISS_DAYS * DAY:
                log.info("demote %s skipped: its PAR2 could not prove it %.1f days ago, asked again after %d days",
                         id, (now - miss[0]) / DAY, PAR2_MISS_DAYS)
                return
            v = self.nzb_ahead.get(str(id))
            if v and v[3:] == ["refused"] and v[:2] == [ls.st_size, ls.st_mtime_ns] and now - v[2] < AHEAD_TTL:
                # the look-ahead found no exact NZB: no second search, the refusal and its replacement as ever
                q = types.SimpleNamespace(reasons=["no_exact_nzb"])
                log.info("demote %s skipped: qualify failed: no_exact_nzb (found ahead)", id)
                st.log_event(db, id, "qualify_failed", {"reasons": list(q.reasons)})
                self._note_nzb_miss(db, id, row, q, {}, now, at=v[2])
                return
            # a peek: qualify takes its own count at its whole-file read. With that read switched
            # off no qualify makes one (a row is proven by its PAR2 or refused), so a counter the
            # day's promotes spent stops no demote.
            used = self.reads.used() if cfg.qualify_full_read else None
            if used is not None and used >= cfg.max_bg_reads:
                log.info("demote %s not tonight: whole-file read cap reached (%d in 20 h)", id, used)
                return
            # qualify reads the file, so it gets the disk path; the DB row keeps the share path
            with self.mu:
                self.own_read.add(id)
            from . import substitute as sub
            # qualify's read of the file also makes the offload's scan, when nothing about the file or its plan changes
            q = self._qualify_named(row, {"lib_path": disk, "bad_sources": st.kv_get(db, f"{sub.BAD_KEY}:{id}"),
                                          **({"need_twins": lambda used=0: backups.grabs_left(db, used)} if (by_twins := self._needs_twins(row)) else {}),
                                          "season_wait": self.season_waiting[(str(row.get("tvdb_id")), row.get("season"))],
                                          "prescan": lambda: ops.prescan_open(id, disk, ls.st_size, head_frac)})
            read = int(getattr(q, "read_bytes", 0) or 0)
            if read:  # a whole-upload read (a download) counts against the night's cap, whatever the verdict
                with self.mu:
                    n["bytes"] += read
                    if id in self.demote_reserved:  # counted now: not twice
                        self.demote_reserved[id] = max(0, self.demote_reserved[id] - read)
                    self._save_night()
            if not q.ok and list(q.reasons) == ["stopped"]:
                self._untry(n, id)  # the runner is stopping: not a try tonight, nothing recorded
                log.info("demote %s deferred: the runner is stopping", id)
                return
            if not q.ok and any(str(r).endswith("_unsure") for r in q.reasons):
                # a partial search or a spent budget: not tonight, and nothing is recorded
                log.info("demote %s not tonight: %s%s", id, ",".join(q.reasons), _struck_words(q))
                self._retry_unsure(n, id, q, now)
                if upload := ((getattr(q, "steps", None) or {}).get("copies") or {}).get("upload"):
                    self._suspect(n, id, upload)  # AltMount failed an identical upload our checks passed
                hs = (getattr(q, "steps", None) or {}).get("hash")
                if isinstance(hs, dict) and hs.get("kind") == "read_fault":
                    # the upload is L but AltMount served other bytes: playback would too
                    self._alert("remote_read_fault", id, first_bad=hs.get("first_bad"),
                                read_faults=hs.get("read_faults", 0))
                return
            twin = ((getattr(q, "steps", None) or {}).get("torrent") or {}).get("twin")
            if twin:  # the other release must be one today's live rebuild accepts: proven like a backup, or no offload
                path2 = q.fields["nzb_path2"]
                try:
                    pb = self.deps.prove_backup(db, {**row, **q.fields}, path2, donor=True)
                except Exception as e:  # noqa: BLE001  # no answer: not tonight
                    log.info("demote %s skipped: its second source could not be proven (%s)", id, type(e).__name__)
                    return
                if not pb["ok"]:
                    why = pb.get("why") or "no proof"
                    if not pb.get("durable") and why.startswith(sub.UNREAD):  # no answer either
                        log.info("demote %s skipped: its second source could not be proven (%s)", id, why)
                        return
                    sub._mark_bad(db, id, path2)  # the next search picks another
                    twin, q = None, dataclasses.replace(q, ok=False, reasons=["no_exact_nzb"], steps={
                        "torrent": {"ok": False, "why": f"second source: {why}"}})
            if not q.ok:
                log.info("demote %s skipped: qualify failed: %s%s", id, ",".join(q.reasons),
                         _struck_words(q))
                bad = {k: v for k, v in (getattr(q, "steps", None) or {}).items()
                       if isinstance(v, dict) and not v.get("ok", True)}
                st.log_event(db, id, "qualify_failed", {"reasons": list(q.reasons), **(
                    {"steps": bad} if bad else {})})
                if list(q.reasons) == ["altmount_suspect"]:
                    # AltMount failed an upload our own checks passed: not tried again tonight
                    # and not "unreachable". The upload is doubted when the night is over
                    # (_settle_doubts); the same night on several rows is AltMount in trouble:
                    # one alert, and no doubt for any of them.
                    self._suspect(n, id, str((bad.get("import") or {}).get("upload") or ""))
                if list(q.reasons) == ["no_restore_path"]:
                    with self.mu:
                        self.restore_miss[str(id)] = now
                    self._kv_set_copy(db, "restore_miss", self.restore_miss)
                # only an answer about the file and its NZB is remembered; a PAR2 not fetched or unreadable,
                # a post that cannot be placed and a check switched off are tonight's trouble. So is a rar
                # set no provider served: qualify words that "no match, not a stored rar set: provider ..."
                self._note_par2_miss(db, id, q, bad, now, ls.st_size, ls.st_mtime_ns)
                self._note_nzb_miss(db, id, row, q, bad, now)
                if "local_damaged" in q.reasons:
                    # L itself has a zeroed hole the upload does not: the library copy plays
                    # wrong there. One alert; the row waits until L changes (a re-download).
                    hs = bad.get("hash") or {}
                    with self.mu:
                        self.damaged[str(id)] = [ls.st_size, ls.st_mtime_ns]
                    self._kv_set_copy(db, "local_damaged", self.damaged)
                    self._once("local_file_damaged", id, first_bad=hs.get("first_bad"),
                               usenet=hs.get("usenet"))
                return
            cols = set(getattr(st, "COLUMNS", None) or FALLBACK_COLUMNS) - set(PROTECTED_COLUMNS)
            fields = {k: v for k, v in (q.fields or {}).items() if k in cols}
            fields.setdefault("last_check_ts", now)
            if not st.update_if(db, id, "whole", **fields):
                log.info("demote %s dropped: row changed during qualify", id)
                return
            if twin:  # a row with no NZB of its own: ops refuses to punch it without this twin
                torrent.set_twin(db, id, twin)
            if by_twins:
                st.kv_set(db, backups.BY_TWINS + str(id), fields.get("sha256"))
            hs = (getattr(q, "steps", None) or {}).get("hash") or {}
            if hs.get("path"):  # which proof ran (par2, par2-rar, full) and why a fallback: the morning report counts them
                st.log_event(db, id, "qualify", {k: hs[k] for k in ("path", "why") if k in hs})
            row = st.get(db, id)
            if short and not (row.get("nzb_path") and (row.get("nzb_path2") or row.get("twin_nzb_path"))):
                head_frac = self._head_frac(row)[0]  # no other release could fill a lost stretch: today's head
            block = self._demote_block(self.clock(), own=id, others=False, req=id in self.req_active, key=self._demote_key(disk))  # qualify takes a while
            if block or self._wanted(row) or not self._may_demote(row) or self._needs_twins(row) and len(twins_raw(row)) < 2:
                log.info("demote %s dropped after qualify: %s", id, block or "wanted again, or not allowed any more")
                return
            # qualify read the whole file and takes minutes: a torrent may have started
            # to seed it, or a link been made, since the first look. Ask again, now.
            try:
                ls = os.lstat(disk)
            except OSError as e:
                log.warning("demote %s dropped: cannot stat L (%s)", id, type(e).__name__)
                return
            if os.path.islink(disk) or ls.st_nlink != 1:
                log.info("demote %s dropped: L became a symlink or got other hardlinks", id)
                return
            g = self.deps.gate(disk)
            if g != "free":
                log.info("demote %s dropped after qualify: glacier gate says %s", id, g)
                return
            if self._grab_pending(row, fresh=True):  # qualify took minutes: a grab may have been queued since
                log.info("demote %s dropped after qualify: the arr queued a grab for it", id)
                return
        if self.stop.is_set():  # before anything local changes: the next start qualifies and demotes it
            self._untry(n, id)
            return
        log.info("demote start %s", id)
        t_demote = time.monotonic()
        with self.mu:
            self.demote_running.add(id)
        try:
            kw = {"head_frac": head_frac} if head_frac is not None and _takes(self.deps.demote, "head_frac") else {}
            if _takes(self.deps.demote, "stop"):
                kw["stop"] = self.stop.is_set
            res = self.deps.demote(db, row, True, **kw)
        except Exception as e:
            log.error("demote %s raised %s: %s", id, type(e).__name__, e)
            log.info("demote end %s: raised in %.0fs", id[:16], time.monotonic() - t_demote)
            why = f"demote {id[:8]} raised {type(e).__name__}: {e}"
            if self._before_link(db, id):
                # L untouched, nothing linked or punched: only this row is off for tonight (it is
                # in n["tried"]); the night goes on unless pre-link failures keep coming
                with self.mu:
                    n.setdefault("prelink", {})[id] = why[:160]
                    count = len(n["prelink"])
                    self._save_night()
                if count >= PRELINK_FAILS_MAX:
                    self._note_failure(self.clock(), f"{count} demotes failed before the link; last: {why}", id=id)
            else:
                self._note_failure(self.clock(), why, id=id)  # no more demotes tonight
            self._alert("demote_failed", id, reason=f"{type(e).__name__}: {e}")
            return
        finally:
            with self.mu:
                self.demote_running.discard(id)
        log.info("demote end %s: %s in %.0fs", id[:16], "ok" if res.ok else "failed", time.monotonic() - t_demote)
        self._after(db, id, "demote", res)
        if res.reason == STOPPED:
            self._untry(n, id)
        if res.ok:
            with self.mu:
                n["bytes"] += max(0, size - read)  # offloaded: the part a whole-upload read did not count yet
                self.demote_reserved.pop(id, None)  # counted now: not twice
                self._save_night()

    # ---- liveness

    def _heartbeat(self, now):
        try:
            tmp = self.heartbeat_path + ".tmp"
            with open(tmp, "w") as fh:
                fh.write(f"{now:.0f}\n")
            os.replace(tmp, self.heartbeat_path)
        except OSError as e:
            log.warning("cannot write heartbeat: %s", type(e).__name__)

    def health(self) -> dict:
        return {"last_pass_ts": self.last_pass, "last_ok_pass_ts": self.last_ok,
                "passes": self.passes, "errors": self.errors, "apply": self.cfg.apply,
                "counts": dict(self.counts), "sound_prints": dict(soundprint.counts),
                "promote_workers": self.promote_workers,
                "worker_deaths": self.worker_deaths,
                "stuck_promotes": sorted(i for i, t in dict(self.promote_started).items()
                                         if self.clock() - t > STUCK_AFTER)}

    def run_forever(self):
        self.serving = self.cfg.apply
        soundprint.sweep()
        if self.cfg.apply:
            try:
                backups.clear_stale_twins(self._open())
            except Exception as e:  # noqa: BLE001  # the next start does it
                log.warning("stale second twins not cleared: %s", type(e).__name__)
        if self.cfg.apply and self.cfg.events:
            threading.Thread(target=self.follow_forever, daemon=True).start()
        guard = threading.Thread(target=self._arr_guard_forever, daemon=True)
        guard.start()
        if self.cfg.apply and self.deps.page_opens is not None and self.deps.weekly is not None:
            threading.Thread(target=self._page_feed_forever, daemon=True).start()
            threading.Thread(target=self._page_check_forever, daemon=True).start()
        if self.cfg.apply:  # idles without /state/slow-swap/plan.json
            from . import slowpull
            threading.Thread(target=slowpull.forever, args=(self.cfg, self.stop), daemon=True).start()
            from . import swapqueue  # idles without /state/swap-queue/plan.json and without a show tagged 2160p
            threading.Thread(target=swapqueue.forever, args=(self.cfg, self.stop), daemon=True).start()
            from . import seededout  # torrents that seeded out and hold a library file's second name
            threading.Thread(target=seededout.forever, args=(self,), daemon=True).start()
            from . import daystatus  # yesterday's counts for the daily home digest
            threading.Thread(target=daystatus.forever, args=(self,), daemon=True).start()
        if self.cfg.apply:  # a look-ahead of its own, never joined: a stop does not wait for it
            threading.Thread(target=self._ahead_forever, daemon=True).start()
        while not self.stop.is_set():
            try:
                self.run_pass()
            except Exception as e:
                self.errors += 1
                log.error("pass failed: %s: %s", type(e).__name__, e)
            self.sleep(self.cfg.pass_seconds)
        guard.join(timeout=arr_guard_join_s())
        try:
            self._arr_guard(self.db(), hold=True)  # a clean stop: the arrs stay guarded across the restart
        except Exception:  # noqa: BLE001
            pass


def arr_guard_join_s() -> float:
    """How long a stop waits for the guard timer's check in flight (a few bounded arr calls)."""
    from . import arr_guard
    return 3 * arr_guard.TIMEOUT_S


# --------------------------------------------------------------------------
# process plumbing


def acquire_lock(db_path):
    """Exclusive flock on a file next to the DB. Returns the open file, or None
    when another instance holds it."""
    fh = open(db_path + ".lock", "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def start_health_server(runner: Runner, spec: str):
    host, _, port = spec.rpartition(":")
    host = host or "127.0.0.1"
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("TIERING_HTTP must be a localhost address")

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] != "/healthz":
                self.send_error(404)
                return
            body = json.dumps(runner.health(), default=str).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer((host, int(port)), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def restore_main(args, env=None, deps=None) -> int:
    """`--restore ID [--release-name]`: restore one row from its restore path (nzb_path2) and
    exit. A dry run unless TIERING_APPLY=1. The runner's own lock is not taken: the restore holds
    the per-id locks, so it can run beside a running runner."""
    try:
        cfg = Config.from_env(env)
        deps = deps or load_deps(cfg)
    except Exception as e:
        log.error("settings: %s: %s", type(e).__name__, e)
        return 2
    i = args.index("--restore")
    if i + 1 >= len(args) or args[i + 1].startswith("-"):
        log.error("--restore needs a row id")
        return 2
    id = args[i + 1]
    db = deps.state.open_db(cfg.db)
    row = deps.state.get(db, id)
    if row is None:
        log.error("restore: no row with id %s", id)
        return 1
    if deps.restore is None:
        log.error("restore: not available")
        return 2
    res = deps.restore(db, row, cfg.apply, "--release-name" not in args)
    log.info("restore %s: ok=%s state=%s %s", id, res.ok, res.state, res.reason)
    return 0 if res.ok else 1


HAND_FAILED_NOTE = "marked failed by hand"


def mark_failed_main(args, env=None, deps=None) -> int:
    """`--mark-failed ID [--undo]`: mark one offloaded row failed, the state a bad chunk
    leaves, so no promote runs for it (a want never promotes a failed row). tierfs keeps
    serving the stub's local head and tail; a read past them gets an error at once, as for a
    missing local file, because the `failed` line goes into the row's fill file (when
    TIERFS_MANIFESTS is set; the runner writes it too, at the next want or pass). --restore
    or --switch-live can still run. `--undo` puts a row marked this way back to offloaded
    and takes the line out again, so a read waits for the promote. A dry run unless
    TIERING_APPLY=1. The state change is a compare-and-set, so a row a promote or demote holds
    is left alone. Reads TIERING_DB, TIERING_APPLY and TIERFS_MANIFESTS: it touches the state
    DB and the row's fill file, nothing else."""
    e = os.environ if env is None else env
    dbpath, apply = e.get("TIERING_DB", ""), e.get("TIERING_APPLY") == "1"
    if not dbpath:
        log.error("settings: TIERING_DB must be set")
        return 2
    if deps is None:
        from . import state as st_mod
        state = st_mod
    else:
        state = deps.state
    i = args.index("--mark-failed")
    if i + 1 >= len(args) or args[i + 1].startswith("-"):
        log.error("--mark-failed needs a row id")
        return 2
    id, undo = args[i + 1], "--undo" in args
    db = state.open_db(dbpath)
    row = state.get(db, id)
    if row is None:
        log.error("mark-failed: no row with id %s", id)
        return 1
    if undo:
        if row["state"] != "failed" or row.get("restore_note") != HAND_FAILED_NOTE:
            log.error("mark-failed --undo: %s is %s (%s), not marked by hand", id, row["state"],
                      row.get("restore_note") or "no note")
            return 1
        frm, to = "failed", {"state": "offloaded", "restore_note": None}
    else:
        if row["state"] != "offloaded":
            log.error("mark-failed: %s is %s, only an offloaded row can be marked", id,
                      row["state"])
            return 1
        frm, to = "offloaded", {"state": "failed", "restore_note": HAND_FAILED_NOTE}
    if not apply:
        log.info("dry run: would set %s %s -> %s", id, frm, to["state"])
        return 0
    if not state.update_if(db, id, frm, **to):
        log.error("mark-failed: %s moved on from %s, nothing changed", id, frm)
        return 1
    state.log_event(db, id, "unmarked_failed" if undo else "marked_failed", {})
    log.info("%s: %s -> %s", id, frm, to["state"])
    _hand_marker(db, id, not undo, e, deps)
    return 0


def _hand_marker(db, id, terminal, env, deps) -> None:
    """The fill-file marker for `--mark-failed` (terminal) and its `--undo`. Best effort: a
    lock held elsewhere (a switch, a promote) leaves it to the runner's next want or pass."""
    fm = getattr(deps, "fill_marker", None) if deps is not None else None
    manifests = env.get("TIERFS_MANIFESTS", "")
    if fm is None and deps is None and manifests:
        from . import ops

        def fm(db, id, terminal, offset=0, recheck=None):
            return ops.sync_fill_failed(db, manifests, id, terminal, offset, recheck)
    if fm is None:
        return
    try:
        res = fm(db, id, terminal, 0, None)
    except Exception as ex:
        log.error("mark-failed %s: fill marker: %s: %s", id, type(ex).__name__, ex)
        return
    if res in ("marked", "cleared"):
        log.info("%s: fill marker %s", id, res)
    elif res:
        log.warning("%s: fill marker not changed (%s); the runner does it at its next pass",
                    id, res)


def switch_main(args, env=None, deps=None, plex=None, **kw) -> int:
    """`--switch-live ID [--check]`: move the players watching row ID onto another release of
    it. This is the automatic switch run by hand (`Runner._switch`): the same substitute (the
    planned alternative, else a live search; no local copy), the same `auto_switch` event and
    the same owner alerts. `--check` only lists the sessions and whether each player accepts
    remote control. Otherwise a dry run unless TIERING_APPLY=1. Like --restore it does not take
    the runner lock. Exit 0: switched, a dry run, or nobody plays the row. 1: nobody could be
    switched (the log and the alert say why). 2: settings or usage."""
    from . import switch_live
    try:
        cfg = Config.from_env(env)
        deps = deps or load_deps(cfg, short_lived=True)
    except Exception as e:
        log.error("settings: %s: %s", type(e).__name__, e)
        return 2
    i = args.index("--switch-live")
    if i + 1 >= len(args) or args[i + 1].startswith("-"):
        log.error("--switch-live needs a row id")
        return 2
    id = args[i + 1]
    db = deps.state.open_db(cfg.db)
    row = deps.state.get(db, id)
    if row is None:
        log.error("switch: no row with id %s", id)
        return 1
    try:
        plex = plex or switch_live.Plex()
        if "--check" in args:
            switch_live.check(row, plex, out=print)
            return 0
    except switch_live.PlexRCError as e:
        log.error("switch %s: %s", id, e)
        return 1
    if getattr(deps, "substitute", None) is None and getattr(deps, "restore", None) is None:
        log.error("switch: restore is not available")
        return 2
    if row["state"] not in ("offloaded", "failed"):
        log.error("switch %s: the row is %s; only an offloaded or failed row is switched", id,
                  row["state"])
        return 1
    e = os.environ if env is None else env
    kw.setdefault("server_url", e.get("TIERING_PLEX_PLAYER_URL") or None)
    res = Runner(cfg, deps)._switch(id, "by hand", by_hand=True, plex=plex, **kw)
    if res is None:
        log.error("switch %s: nothing was done (busy, or a fault: see the lines above)", id)
        return 1
    out = res["outcome"]
    log.info("switch %s: %s (%s)", id, out or "nothing to do", res["detail"])
    if out in ("switched", "dry_run"):
        return 0
    return 0 if out is None and "no session" in res["detail"] else 1


def shorten_main(args, env=None, deps=None) -> int:
    """`--shorten ID [--check]`: cut the local start of offloaded movie ID down to TIERING_SHORT_START_S of play (300 s
    when that is off), or with TIERING_FULLY_REMOTE that of any offloaded file to a few MB, as the nightly step does. `--check` changes nothing and says what would be freed, or why not.
    Otherwise a dry run unless TIERING_APPLY=1. Like --restore it does not take the runner lock: the row's own lock
    keeps the service off it. Exit 0: shortened, or it could be. 1: refused. 2: settings or usage."""
    i = args.index("--shorten")
    if i + 1 >= len(args) or args[i + 1].startswith("-"):
        log.error("--shorten needs a row id")
        return 2
    try:
        cfg = Config.from_env(env)
        deps = deps or load_deps(cfg, short_lived=True)
        db = deps.state.open_db(cfg.db)
    except Exception as e:
        log.error("settings: %s: %s", type(e).__name__, e)
        return 2
    id, apply = args[i + 1], cfg.apply and "--check" not in args
    res = Runner(cfg, deps)._shorten(db, id, apply, 0.0 if cfg.fully_remote else cfg.short_start_s or SHORT_START_S)
    log.info("shorten %s: %s%s", id, "" if apply or not res.ok else "check: ", res.reason)
    return 0 if res.ok else 1


def undo_main(args, env=None, deps=None) -> int:
    """`--undo-substitute NEW_ID`, run as `python -m offload.runner --undo-substitute NEW_ID`: put
    the original release back where a substitute swap replaced it (the new id is in the
    `substituted` event). A dry run unless TIERING_APPLY=1. Possible while the original's stub
    and manifest (a local original: its hold) are kept. Does not take the runner lock. It
    builds no indexer, AltMount or provider client (`wiring.undo_deps`), and a setting that
    cannot be read is exit 2, not a traceback."""
    i = args.index("--undo-substitute")
    if i + 1 >= len(args) or args[i + 1].startswith("-"):
        log.error("--undo-substitute needs the new row id")
        return 2
    try:
        cfg = Config.from_env(env)
        from . import substitute as sub
        from . import wiring as wiring_mod
        state = deps.state if deps is not None and getattr(deps, "state", None) else _state_module()
        d = wiring_mod.undo_deps(cfg, env)
        db = state.open_db(cfg.db)
    except Exception as e:
        log.error("settings: %s: %s", type(e).__name__, e)
        return 2
    res = sub.undo_substitute(db, args[i + 1], d, apply=cfg.apply)
    log.info("undo %s: %s", args[i + 1], res.reason)
    return 0 if res.ok else 1


def _state_module():
    return importlib.import_module(f"{__package__}.state")


def main(argv=None, env=None, deps=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["restub"]:
        from . import restub  # one-shot repair command, no runner lock or loop
        return restub.main(argv, env)
    once = "--once" in args
    reset = "--reset-redownload" in args
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(Redact())
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(handler)
    root.setLevel(logging.INFO)
    if args[:1] == ["bulk-restore"]:  # the drill: its own flags, the runner lock only with --apply
        from . import bulk_restore
        return bulk_restore.main(args[1:], env)
    if "--restore" in args:
        return restore_main(args, env, deps)
    if "--switch-live" in args:
        return switch_main(args, env, deps)
    if "--shorten" in args:
        return shorten_main(args, env, deps)
    if "--undo-substitute" in args:
        return undo_main(args, env, deps)
    if "--mark-failed" in args:
        return mark_failed_main(args, env, deps)
    try:
        cfg = Config.from_env(env)
    except ValueError as e:
        log.error("config: %s", e)
        return 2
    if not cfg.apply and not cfg.gate_path_map:
        log.warning("TIERING_GATE_PATH_MAP is not set: the glacier gate would read every "
                    "file as free (APPLY refuses to start without it)")
    lock = acquire_lock(cfg.db)
    if lock is None:
        log.error("another runner holds the lock for %s", cfg.db)
        return 1
    try:
        log.info("runner starting (%s)", "APPLY" if cfg.apply else "dry run")
        if os.environ.get("TIERING_NIGHT_FILE"):
            log.info("night record file from TIERING_NIGHT_FILE: %s", os.environ["TIERING_NIGHT_FILE"])
        alerting.log_reach(env if env is not None else os.environ)
        try:
            deps = deps or load_deps(cfg)
        except Exception as e:  # a missing or bad setting; the messages name settings, not values
            log.error("settings: %s: %s", type(e).__name__, e)
            return 2
        runner = Runner(cfg, deps)
        if reset:
            rd = runner.redownloader()
            if rd is None:
                log.error("--reset-redownload needs TIERING_APPLY=1 and the arr settings")
                return 2
            n = rd.reset(runner.db())
            log.info("re-download list cleared (%d rows forgotten); the next nightly check marks again "
                     "what is still lost", n)
            return 0
        runner.announce_only_paths()
        if once:
            try:
                runner.relink_moved_mount()
                runner.run_pass(wait=True)
            except Exception as e:
                log.error("pass failed: %s: %s", type(e).__name__, e)
                return 1
            return 0
        srv = start_health_server(runner, cfg.http)
        from . import substitute as sub

        def on_stop(*_):
            runner.stop.set()
            sub.STOP.set()  # a hash build must not hold the shutdown (join waits for its thread)
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, on_stop)
        runner.sleep = lambda s: runner.stop.wait(s)
        try:
            runner.relink_moved_mount()
            runner.run_forever()
        finally:
            srv.shutdown()
            runner.join()
        return 0
    finally:
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
