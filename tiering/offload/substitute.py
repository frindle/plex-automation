"""Live substitute: replace a dead release while someone is watching it, with no local copy.

`ops.restore_from_path` copies the whole replacement to local disk before anything switches.
This module does not. It is the switch target of `switch_live` (the `restore` callable it is
given), and it keeps nothing on local disk but a head, a tail and a hole, like any offloaded row:

1. `choose`: the planned alternative (`nzb_path2`) when every article is on every provider;
   else, when it is missing, dead, not the same cut or its check fails, a live search of the
   indexers with the qualify rules (`qualify.score_restore`: at or above the quality floor, a
   different upload with no message-id shared with `nzb_path` or the planned one, every segment
   STATed on every provider) and the rules of `qualify.Fit`, because the viewer is not asked:
   the same cut and language words by its name, the nearest resolution first (the same, then
   higher, then lower). Last, the pick is imported and its first bytes are probed (`probe.py`)
   beside those of our own stub: the run time must agree within `runtime_tol` and the first
   sound track must be in the same language, or it is dropped as another cut. What cannot be
   proved is dropped too. A search that finds nothing, or could not be checked, changes
   nothing: the caller leaves the player alone and alerts, and the events `substitute_pick` and
   `substitute_failed` say why each candidate was dropped. It never guesses.
2. `build`: import the NZB through AltMount, make a remote-backed stub (head and tail read from
   the remote, the middle a hole) and a *pending* manifest (no chunk list yet), point the library
   path at the new tierfs entry, and move the row's identity over: the new release gets a new id
   and the row (`nzb_path` = the new release, `lib_path` = L); the old row is retired
   (`failed`, RESTORED_NOTE, so the orphan cleanup removes its stub after the grace days) and
   gets a `release_dead` event. A `restore_done` event on the old id names the new file, which
   is what `switch_live` reads to find it. `switch_live` then maps the offset and moves the player
   as soon as it can place it (about a minute), long before any hash exists.
3. the hash build: one background read of the new release at line rate, like promote's read-ahead.
   Until it ends tierfs serves the middle from the remote and checks each chunk for a zero run
   (AltMount zero-fills a missing segment): a zero run is EIO, never bad bytes. The same read
   feeds the whole file's SHA-256 (the stub's head, each chunk, the stub's tail). When every
   chunk is hashed the row gets that `sha256`, the chunk list is written and the manifest is
   rewritten without `pending`: from then on it is a row like any other, and promote checks
   what it fetches against these records (each chunk's BLAKE3, then the whole file's SHA-256).
   A substitute has no earlier copy to be compared with, so the records say "the bytes this
   release served when it was taken, with no missing segment", and a promote that reads
   anything else fails as it does for every row.

`restore_from_path` stays for the non-live "bring it back" case only. Everything the module
talks to (indexers, AltMount, providers, the NZB archive) is passed in, so tests use fakes.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Callable

import blake3

from . import backups as bk
from .altmount import AltMountNotFound
from . import nntp_stat
from . import ops
from . import pacing
from . import paths
from . import probe as probe_mod
from . import sha256resume
from .newznab import nzb_named_resolution, parse_resolution
from . import qualify
from . import state as st
from . import subkeep
from . import usenet_read

log = logging.getLogger(__name__)

# AltMount zero-fills a whole missing article (about 384-768 KB decoded). Real media holds zero runs
# of tens of KB (digital silence in LPCM audio), so the threshold is well above that and below
# half of the smallest article: an article cut by a chunk boundary leaves one side of >= 192 KB.
ZERO_RUN = 128 * 1024
SEAMS_MAX = 512 * ops.MIB  # most to fetch for cue-aligned ends: seconds of film, not the minutes behind an index that stops early
SEARCH_COOLDOWN_S = 6 * 3600.0  # a row whose live search found nothing is not searched again sooner
# replacements whose articles are gone that are tried for a file that is still whole; each costs one of the day's NZB
# grabs. 7 days on the server: 947 grabs less for 8 of 291 replacements (homelab-dr 5469zzzn)
MAX_GONE_WHOLE = 6
SEARCH_FAULT_RETRY_S = 600.0  # a search that could not be done or checked may be tried again this soon
DEAD_PREFIX = ".dead-"
PROBE_LEN = 8 * 1024 * 1024  # the first bytes of a file that are probed for its run time and sound
RUNTIME_TOL_S = 20.0  # two files of the same cut differ by less than this, or by RUNTIME_TOL_FRAC
RUNTIME_TOL_FRAC = 0.005
MAX_NAMED = 20  # dropped candidates named in one event


_ZEROS = b"\x00" * ZERO_RUN


def has_zero_run(b: bytes, n: int = ZERO_RUN) -> bool:
    return (_ZEROS if n == ZERO_RUN else b"\x00" * n) in b


@dataclass
class Deps:
    """What the substitute talks to. `stat_raw(raw)` is qualify's STAT of NZB bytes on every
    provider ("ok", "missing" or "unchecked"); `read_nzb(path)` gives the NZB as AltMount takes it;
    `archive(raw, title)` stores it and returns its path; `ids_of(raw)` its message-ids;
    `score(row, indexers, own_ids, stop_at, verify)` is `qualify.score_restore`. With `fit`
    (`qualify.Fit`) the search uses the substitute's name and nearest-resolution rules, and with
    `probe` (`probe.probe_bytes`) a pick's run time and sound are compared with our own file's
    before it is taken; without them neither check runs."""
    indexers: object
    importer: object
    reader: object
    stat_raw: Callable  # raw NZB -> "ok"|"missing"|"unchecked": every article is on some provider
    read_nzb: Callable
    archive: Callable
    ids_of: Callable
    score: Callable
    notify: Callable | None = None
    manifest_dir: str = ""
    tierfs_mount: str = ""
    path_map: object = None
    mount_wait: float = 30.0
    head_frac: float | None = None
    head_min_s: float = 1200.0  # TIERING_HEAD_MIN_S: a swap keeps this much play time as its head
    backup: tuple | None = None  # (NZB bytes, title) of another release: archived as the new row's backup (nzb_path2)
    stat_pool: Callable | None = None  # ids -> how many of these articles no provider has (the start of a standing import)
    stat_both: Callable | None = None  # as stat_raw, but every article is on every provider (shortstart.gather)
    fetched: bool = False  # set by the build: it began to download the new file, so the swap queue keeps its booking
    small: bool = False  # only the smallest part is downloaded (fully remote), or the build is refused: NOT_SMALL
    clock: Callable = time.time
    spawn: Callable = None  # spawn(fn): run the hash build; default: a daemon thread
    cooldown_s: float = SEARCH_COOLDOWN_S
    fit: Callable | None = None
    probe: Callable | None = None
    probe_len: int = PROBE_LEN
    runtime_tol_s: float = RUNTIME_TOL_S
    runtime_tol_frac: float = RUNTIME_TOL_FRAC
    reads: object = None  # bgreads.ReadCounter: the hash build's whole-file read takes one first
    spot_check: Callable | None = None  # usenet_read.spot_check(raw) on every provider: "" or what is wrong
    swap_day_bytes: int | None = None  # new copies, per rolling 24 h (None: no cap)
    plex: object = None  # snapshot(rk), rating_key_of(path), rating_keys(paths), apply(rk, state): the watch state
    arr: object = None  # check(row, share, size) -> "synced"|"pending"|"unknown": the arr's file record
    plex_idle: Callable | None = None  # asked again before the swap is committed and while the hash is built: False defers it
    open_holders: Callable | None = None  # open_holders(path) -> pids with the file open; a local original is swapped out only while none does
    peek: Callable | None = None  # peek(raw) -> "encrypted"|"clear"|"unknown" (rar_peek): born refuses an encrypted RAR set; None = unknown
    page_open: bool = False  # the swap is for a page that was opened: a viewer waits for it
    heard: Callable | None = None  # heard(lib_path) -> the languages its viewers are listening to now
    donor: bool = False  # a live rebuild's source, scaled into our picture: any resolution class (same_cut donor)


NOT_SMALL = "cannot start with its smallest part"  # born answers it with rc NOT_SMALL_RC; the normal head is the way then
LOCAL_OPEN = "the local file is open; deferred"  # not a failure: the runner keeps no cooldown for it
OVER_DAY = "bigger than the whole day's limit for new copies"
NO_ROOM = "no room in the day's limit for new copies"  # born answers it with rc NO_ROOM_RC
SMALL_MORE = 150 * 10 ** 6  # beside the small start: header, tail and the proofs of its copies (about 28 MB each)
READS_SPENT = "the cap on whole-file background reads is spent; deferred"
STOPPED = "the runner is stopping; deferred"
DEFER_S = 3600.0  # after a deferral nothing is imported or fetched for this row for this long
BAD_KEY = "substitute_bad"  # per row: the archived NZBs of releases that failed their proof
BAD_MAX = 8
# refusals of the planned alternative that no later try can undo (a junk or broken upload, another cut): it goes on
# the BAD_KEY list, so it is not imported again and the weekly check finds the row another (12-19: 8 rows, 30 tries)
UNPROBEABLE = "its first bytes cannot be probed"
DURABLE_REFUSALS = tuple(f"it cannot be imported or read (ImportFailed: {w})"
                         for w in ("passworded", "rar_unreadable", "no_media")) + ("another cut:", "another format class", UNPROBEABLE)

UNREAD = ("it cannot be imported or read", "a stretch cannot be read")  # not durable: a question not answered


def _local_open(lib, d: Deps) -> bool:
    """True when something has the local original open, or that cannot be told (the swap waits).
    Without an `open_holders` check nothing is asked (tests, by-hand tools without one)."""
    if d.open_holders is None:
        return False
    try:
        return bool(d.open_holders(lib))
    except Exception:  # noqa: BLE001
        return True


def _fail(reason, **kw):
    return {"ok": False, "reason": reason, **kw}


def _first(langs):
    return langs[0] if langs else None


def name_change(row, remote, d: Deps) -> str | None:
    """Why the release at `remote` cannot take the row's place under its Plex item, or None.
    Plex keeps an item, and with it every user's watch state, by the file's path: a release
    with another extension would be a new item, and the server's token can carry over the
    owner's state only. A row Plex knows (it has a `rating_key`) takes only a release that
    keeps its file name."""
    if not row.get("rating_key") or not row.get("lib_path"):
        return None
    lib, why = ops._resolve_lib(row["lib_path"], d.path_map)
    if why:
        return None  # build says why
    if os.path.splitext(lib)[1].lower() in (".mp4", ".avi") and os.path.splitext(str(remote))[1].lower() == ".mkv":
        return None  # the stem stays (_restore_name); settle_plex reads back whether Plex kept the item
    if ops._restore_name(remote, lib, True) != os.path.basename(lib):
        return ("its file name would differ from the library's (another extension): Plex would "
                "make a new item and the other users' watch state would be lost")
    return None


def own_facts(row, d: Deps) -> dict:
    """What our own file is, from the head its stub holds (a local file: its first bytes):
    what `probe.parse` gives (run time, sound tracks with channels, subtitles, picture size).
    The run time falls back to the one the arr measured (`play_ms`)."""
    facts = {"duration_s": None, "audio": [], "subs": [], "height": None}
    try:
        if row.get("state") == "whole":  # a local file: its own head, from disk
            lib, why = ops._resolve_lib(row["lib_path"], d.path_map)
            if why:
                raise OSError(why)
            with open(lib, "rb") as f:
                facts = d.probe(f.read(d.probe_len))
        else:
            with open(row["stub_path"], "rb") as f:
                facts = d.probe(f.read(min(d.probe_len, int(row.get("head_len") or 0))))
    except Exception as e:  # noqa: BLE001  # no stub, no ffmpeg: the fallback decides
        log.warning("%s: our own file cannot be probed (%s)", row.get("id"), type(e).__name__)
    if not facts.get("duration_s") and row.get("play_ms"):
        facts = {**facts, "duration_s": int(row["play_ms"]) / 1000.0}
    return {**facts, "size": row.get("size")}


def _langs_covered(own: list, new: list) -> bool:
    """Every labelled language of `own` is in `new`, and `new` has at least as many tracks."""
    have = {x for x in new if x}
    return len(new) >= len(own) and all(x in have for x in own if x)


def _tracks(f: dict) -> list:
    """The sound tracks of a probe result with their channels and codec class. A result that
    only lists languages (`audio`) has tracks with nothing known about them."""
    t = f.get("audio_tracks")
    if t is not None:
        return list(t)
    return [{"lang": x, "codec": None, "channels": None, "lossless": None}
            for x in (f.get("audio") or [])]


def _lead_track(f: dict) -> list:
    """[[codec, channels]] of the first sound track (a small fact to keep), [] when none is known."""
    t = _tracks(f)
    return [[t[0].get("codec"), t[0].get("channels")]] if t else []


def audio_covered(own: list, new: list) -> str | None:
    """None when every sound track of `own` is matched in `new` by a track in the same language
    (an unlabelled one of ours: any language) with at least as many channels and, when ours is
    lossless, a lossless codec too. Else why not. One main track of `new` may match several of
    ours: a second copy of the same mix (an E-AC3 5.1 beside DTS-HD MA 5.1, a stereo downmix) is
    nothing a viewer loses when a track as good is there. A commentary is content of its own:
    each of ours needs a commentary of its own in `new`. Channels that cannot be read on either
    side are a difference: TrueHD 7.1 is never replaced by AAC 2.0 on a guess."""
    mains = [n for n in new if not n.get("commentary")]
    comments = [n for n in new if n.get("commentary")]  # used up one for one
    order = sorted(own, key=lambda t: (t.get("lang") is None, -(t.get("channels") or 0)))
    for t in order:
        com = bool(t.get("commentary"))
        kind = "commentary" if com else "sound"
        what = t.get("lang") or "an unlabelled language"
        pool = [n for n in (comments if com else mains)
                if t.get("lang") is None or n.get("lang") == t.get("lang")]
        if not pool:
            return f"it has no {kind} track in {what}"
        if t.get("channels") is None:
            return "the channels of our own sound track cannot be read"
        good = [n for n in pool if n.get("channels") is not None and n["channels"] >= t["channels"]
                and (n.get("lossless") or not t.get("lossless"))]
        if not good:
            return (f"its {kind} in {what} is worse than ours ({t['channels']} channels"
                    f"{', lossless' if t.get('lossless') else ''}): fewer channels, a lossy codec "
                    "or not readable")
        if com:
            comments.remove(min(good, key=lambda n: n["channels"]))
    return None


def objects_kept(own: dict, new: dict) -> str | None:
    """None when `new` has Atmos or DTS:X sound in every language ours has it in (`english_bar`: only
    English counts beside an English main sound). Asked only for a file that still plays whole, which
    simply stays; a viewer of a damaged one gets plain sound rather than nothing."""
    own, new = assume_lang(own, new)
    have = {t.get("lang") for t in _tracks(new) if t.get("objects")}
    for t in _tracks(english_bar(own)):
        if t.get("objects") and not (t.get("lang") in have or t.get("lang") is None and have):
            return "it lacks the Atmos or DTS:X sound ours has"
    return None


def picture_size_kept(own: dict, new: dict) -> str | None:
    """None unless the file's real size says a noticeably smaller picture than ours, in H.264
    terms (`qualify.PICTURE_MIN_FRAC`; HEVC and AV1 count double). It holds for a season pack's
    episode and a planned alternative too, whose listing size says nothing of the one file."""
    a, b = own.get("size"), new.get("size")
    if not a or not b:
        return None
    mine = int(a) * qualify._avc_equiv(own.get("vcodec") or "")
    theirs = int(b) * qualify._avc_equiv(new.get("vcodec") or "")
    if theirs >= mine * qualify.PICTURE_MIN_FRAC:
        return None
    return (f"a noticeably smaller picture: {int(b) / 1e9:.2f} GB {new.get('vcodec') or '?'} "
            f"against our {int(a) / 1e9:.2f} GB {own.get('vcodec') or '?'}")


def hdr_kept(own, new) -> str | None:
    """None when `new` keeps our picture's HDR, else why not. Every HDR layer of ours (HDR10,
    HLG, Dolby Vision) must be in `new`; a Dolby Vision picture with no HDR10 or HLG layer under
    it (profile 5) never replaces one that is not Dolby Vision: off a Dolby Vision screen its
    colours are wrong. Ours unread (an older probe): nothing to hold it to."""
    if own is None:
        return None
    if new is None:
        return "its picture's HDR cannot be read, so ours cannot be proved kept"
    lost = [x for x in own if x not in new]
    if lost:
        names = {"pq": "HDR10", "hlg": "HLG", "dv": "Dolby Vision"}
        return f"it lacks the {', '.join(names.get(x, x) for x in lost)} ours has"
    if "dv" in new and "dv" not in own and not ({"pq", "hlg"} & set(new)):
        return ("its Dolby Vision has no HDR10 layer under it (profile 5): wrong colours off "
                "a Dolby Vision screen")
    return None


def class_kept(own: dict, new: dict, own_ext: str, new_ext: str) -> str | None:
    """None when `new` is the same format class as our file (container, video codec, bit depth,
    HDR layers), else why not: only classes that passed the offload tests may be offloaded. A
    fact of ours that is unknown (None) holds nothing to account."""
    if (own_ext or "").lower() != (new_ext or "").lower():
        return f"another format class (container {new_ext or '?'}, ours {own_ext or '?'}): not passed the offload tests"
    for k, what in (("vcodec", "video codec"), ("bit_depth", "bit depth")):
        if own.get(k) is not None and new.get(k) != own[k]:
            return (f"another format class ({what} {new.get(k) or '?'}, ours {own[k]}): "
                    "not passed the offload tests")
    for k, what in (("cc", "closed captions"), ("interlaced", "interlacing"), ("vstreams", "picture track count")):
        if own.get(k) is not None and new.get(k) != own[k]:
            return f"another format class ({what} differ from ours): not passed the offload tests"
    if own.get("height") is not None and new.get("height") is not None and \
            (own["height"] <= 1088) != (new["height"] <= 1088):
        return "another format class (HD against UHD): not passed the offload tests"
    if own.get("hdr") is not None and set(new.get("hdr") or ()) != set(own["hdr"]):
        return "another format class (HDR layers differ from ours): not passed the offload tests"
    return None


def _relabel(f: dict, lang: str) -> dict:
    """`f` with every unlabelled sound track (and its entry in `audio`) put in `lang`."""
    out = dict(f)
    if f.get("audio_tracks") is not None:
        out["audio_tracks"] = [t if t.get("lang") else {**t, "lang": lang} for t in f["audio_tracks"]]
    out["audio"] = [x or lang for x in (f.get("audio") or [])]
    return out


def assume_lang(own: dict, new: dict) -> tuple:
    """`own` and `new`, where one file's sound is wholly unlabelled (no main track has a language)
    and the other's main tracks are all in one language, with the unlabelled one taken to be in
    that language. Muxers often leave the original sound unlabelled, and a release whose name
    says another language was dropped before it got here (qualify: "other language words in its
    name"). With two languages on the labelled side, which one an unlabelled track holds cannot
    be told: nothing is assumed and the bar below decides as before."""
    def langs(f):
        mains = [t for t in _tracks(f) if not t.get("commentary")]
        return mains, {t["lang"] for t in mains if t.get("lang")}
    mo, lo = langs(own)
    mn, ln = langs(new)
    if mo and mn and not lo and len(ln) == 1:
        return _relabel(own, next(iter(ln))), new
    if mo and mn and not ln and len(lo) == 1:
        return own, _relabel(new, next(iter(lo)))
    return own, new


ENG = "eng"


def english_bar(own: dict, keep=()) -> dict:
    """`own` as a replacement whose first sound is English must cover it: only English matters
    (Penn 12-19, "we should just care that there is english audio"), so when ours has English main
    sound only its English and unlabelled tracks need a match and a German or Nordic dub of ours may
    go, but none in `keep` (what somebody is listening to right now; Penn 12-31).
    A file with no English main sound is returned as it is: every language of it is kept."""
    if not any(t.get("lang") == ENG and not t.get("commentary") for t in _tracks(own)):
        return own
    out = dict(own)
    if own.get("audio_tracks") is not None:
        out["audio_tracks"] = [t for t in own["audio_tracks"] if t.get("lang") in (ENG, None, *keep)]
    out["audio"] = [x for x in (own.get("audio") or []) if x in (ENG, None, *keep)]
    return out


def same_cut(own: dict, new: dict, d: Deps, donor: bool = False, subs_kept: bool = False, keep=()) -> str | None:
    """None when `new` is the same cut at the same resolution with sound and subtitles at least
    as good as `own`, else why not. A fact that cannot be read counts as a difference: nothing
    is taken on a guess. The resolution is the class of its width and height together (a
    cropped scope picture is of the class of its width), and an unknown one on either side is
    refused. HDR: every HDR layer we have (`hdr_kept`). Sound: every language and commentary we have, with at least as many
    channels and a lossless codec where ours is (`audio_covered`); a release (swap or `donor`) whose first sound is
    English needs only our English and unlabelled tracks (`english_bar`). Subtitles are held to the same bar only when ours has any, and a forced
    subtitle track of ours (it translates the foreign-language parts) needs a forced track in the
    same language in `new`; if its subtitle streams cannot be read, that is refused too. A file
    whose sound is wholly unlabelled is taken to be in the other's one language (`assume_lang`).
    `donor`: `new` only fills a live rebuild's stretch, scaled and cropped into our own picture
    (stitch.plan proves the framing), so any resolution class and picture size will do; HDR of
    ours still needs HDR in it (an SDR picture cannot fill ours), but not our Dolby Vision layer
    over an HDR10 or HLG base, which the rebuilt stretch never carries. `subs_kept` (a donor's only): the
    rebuild puts back our own kept subtitle packets (subkeep), so its subtitles are not checked."""
    a, b = own.get("duration_s"), new.get("duration_s")
    if not b:
        return "its run time cannot be read, so the same cut cannot be proved"
    if not a:
        return "our own run time is not known, so the same cut cannot be proved"
    if abs(a - b) > max(d.runtime_tol_s, a * d.runtime_tol_frac):
        return f"another cut: its run time differs by {int(abs(a - b))} s"
    ra = own.get("res") or probe_mod.res_class(own.get("width"), own.get("height"))
    rb = new.get("res") or probe_mod.res_class(new.get("width"), new.get("height"))
    if not ra or not rb:
        return "a picture size cannot be read, so the same resolution cannot be proved"
    if ra != rb and not donor:
        return f"another resolution: {rb} class against our {ra}"
    own_hdr = own.get("hdr")
    if donor and own_hdr and {"pq", "hlg"} & set(own_hdr):
        own_hdr = [x for x in own_hdr if x != "dv"]
    bad = hdr_kept(own_hdr, new.get("hdr"))
    if bad:
        return bad
    bad = None if donor else picture_size_kept(own, new)
    if bad:
        return bad
    if not new.get("audio"):
        return "no sound track was found in it"
    own, new = assume_lang(own, new)  # one side unlabelled: the other's one language
    if _first(new.get("audio")) == ENG:  # a donor too: a track of ours it lacks gets its best other sound in the rebuilt stretch
        first, own = english_bar(own), english_bar(own, keep)
    else:
        first = own
    if (a := _first(first.get("audio"))) != (b := _first(new.get("audio"))):
        return "its first sound track " + ("is in another language" if a and b else "or ours is not labelled, so the same language is not proved")
    bad = audio_covered(_tracks(own), _tracks(new))  # every language and commentary of ours
    if bad:
        return bad
    if donor and subs_kept:
        return None
    if not _langs_covered(own.get("subs") or [], new.get("subs") or []):
        return "it has fewer subtitle tracks, or lacks a language ours has"
    forced = [x for x in (own.get("subs_forced") or [])]
    if forced:
        nf = new.get("subs_forced")
        if nf is None:
            return "its forced subtitle tracks cannot be read, so ours cannot be proved kept"
        if any(x not in nf for x in forced):
            return ("it lacks the forced subtitle track ours has (translates foreign-language "
                    "parts)")
    return None


UNFIT = "not a copy that may take our file's place"  # about the release itself: the same one is refused again
OTHER_FILM = "not our film's cut, sound or HDR"  # as UNFIT, for a film upgrade: what `swapproof.compare` says


def uhd_why(own: dict, new: dict, d: Deps) -> str | None:
    """None when `new` may take our episode's place (`born.py --episode-id`), else why not: HEVC and 2160p, English
    sound of 5.1 or more first, our cut, and nothing of ours lost but subtitles in other languages."""
    own, new = assume_lang(own, new)
    first = (_tracks(new) or [{}])[0]
    if new.get("vcodec") != "hevc" or new.get("res") != 2160:
        return f"its picture is {new.get('vcodec') or '?'} {new.get('res') or '?'}, not HEVC 2160"
    if first.get("lang") != ENG or (first.get("channels") or 0) < 6:
        return "its first sound track is not English 5.1 or better"
    eng = {k: [x for x in own.get(k) or [] if x in (ENG, None)] for k in ("subs", "subs_forced")}
    return same_cut({**own, "res": 2160, **eng}, new, d) or objects_kept(own, new)


def avi_why(own: dict, new: dict, d: Deps) -> str | None:
    """As `uhd_why`, for an .avi of ours (no GPU rebuild): another master with a larger picture will do, never a smaller
    one; an .avi seldom labels its sound, so ours counts as English beside an English one (`_same_sound` compares them)."""
    first = (_tracks(new) or [{}])[0].get("lang")
    if not _tracks(own):
        return "our own sound cannot be read"
    if first not in (ENG, None):
        return "its first sound track is not English"
    if (new.get("res") or 0) < (own.get("res") or 0):
        return f"another resolution: {new.get('res') or '?'} class against our {own['res']}"
    return same_cut({**(_relabel(own, ENG) if first else own), "res": new.get("res")}, new, d)


def _same_sound(row, old, stub, own: dict, new: dict, d: Deps) -> str | None:
    """None when the sound five minutes in is our episode's (`old`: our file or its stub), else why not. A subtitle
    file beside the episode is timed to our file: then both must start at the same second."""
    from . import switch_live
    m = switch_live.default_map(300.0, old, stub, own["duration_s"], new["duration_s"])
    if m["why"] in ("read_failed", "short_read", "no_numpy"):  # no answer: this release is not struck for it
        raise OSError(f"sound not compared: {m['why']}")
    if not m["ok"]:
        return f"its sound is not our episode's ({m['why']})"
    folder, name = os.path.split(os.path.splitext(row["lib_path"])[0])
    beside = [n for p in paths.disk_paths(folder, ops._path_pairs(d.path_map)) or [folder] for n in os.listdir(p)]
    if abs(m["new_s"] - 300) > 1 and any(
            n.startswith(name + ".") and n.lower().endswith((".srt", ".ass", ".ssa", ".sub", ".sup", ".vtt")) for n in beside):
        return "it starts at another second than ours, and a subtitle file lies beside the episode"
    return None


IMPORTS_KEY = "substitute_imports"
SWEEP_MAX = 5  # refused imports retried per choose()


def _imports(db) -> dict:
    return _all(db, IMPORTS_KEY)


def _note_import(db, d: Deps, remote, row_id):
    """Record an import this code made for a candidate (AltMount's job id and the path it
    gave back), so a refused one can be removed again by that id and no other way. None when
    the importer does not tell its job ids."""
    job = (getattr(d.importer, "job_of", None) or (lambda _r: None))(remote)
    if not job:
        return None
    _put(db, IMPORTS_KEY, str(job), {"remote": remote, "row": row_id, "ts": d.clock()})
    return str(job)


def forget_import(db, remote) -> None:
    """The release at `remote` became a row's file: its records are not candidates any more."""
    try:
        for j, r in _imports(db).items():
            if r.get("remote") == remote:
                _del(db, IMPORTS_KEY, j)
    except Exception as e:  # noqa: BLE001
        log.warning("substitute: import records not updated (%s)", type(e).__name__)


def _drop_import(db, d: Deps, job) -> bool:
    """Remove the import recorded under `job` through AltMount's own API, when it was refused
    and no row uses its path. True when it is gone (or never was). A failure keeps the record
    so a later pass tries again. Only a recorded job id is ever removed, never a name."""
    imp = _imports(db)
    rec = imp.get(job)
    if not rec:
        return True
    rm = getattr(d.importer, "remove", None)
    if rm is None:
        return False
    remote = rec.get("remote")
    if db.execute("SELECT 1 FROM files WHERE ? IN (remote_path, twin_remote_path, twin2_remote_path) LIMIT 1", (remote,)).fetchone():
        _del(db, IMPORTS_KEY, job)  # a row holds this path: it is no candidate now, and stays
        return True
    if any(j != job and r.get("remote") == remote and not r.get("refused") for j, r in imp.items()):
        return False  # another candidate was imported to the same path and is not refused
    try:
        rm(job)
    except Exception as e:  # noqa: BLE001  # AltMount down, or the call failed
        log.warning("substitute: a refused import could not be removed (%s)", type(e).__name__)
        return False
    _del(db, IMPORTS_KEY, job)
    return True


def _refuse_import(db, d: Deps, job) -> None:
    if not job:
        return
    rec = _imports(db).get(job)
    if rec:
        _put(db, IMPORTS_KEY, job, {**rec, "refused": True})
    _drop_import(db, d, job)


def sweep_imports(db, d: Deps) -> int:
    """Retry the removal of refused candidates an earlier try could not remove."""
    n = 0
    for job, rec in list(_imports(db).items()):
        if rec.get("refused") and n < SWEEP_MAX:
            n += 1
            _drop_import(db, d, job)
    return n


_RES_CLASSES = (2160, 1080, 720)


def _other_res(named: int, ours: int) -> bool:
    """an NZB whose names say another resolution class than the source's: same_cut always
    refuses those outside a live rebuild (Deps.donor). Unsaid or unknown on either side refuses nothing."""
    return named in _RES_CLASSES and ours in _RES_CLASSES and named != ours


def _subs_kept(row, d: Deps, mine) -> bool:
    # a row not offloaded yet is asked about for its offload, which keeps its subtitle packets itself
    return bool(d.donor and mine is not None and (row.get("state") in ("whole", "offloading") or subkeep.covers_subs(
        row.get("stub_path"), row["id"], row.get("sha256"), len(mine.get("subs") or []))))


class _WrongBytes(Exception):
    """The bytes written to the stub are not the ones that were probed."""


class _Unprobeable(Exception):
    """The probe failed on the bytes themselves (not on running it): the same bytes fail every time."""


def _probe(d, head):
    """`d.probe(head)`. A fault of running it (OSError, timeout) passes as it is: a later try may work.
    Any other fault is the bytes' (`probe.parse` could not read what ffmpeg said): _Unprobeable."""
    try:
        return d.probe(head)
    except (OSError, subprocess.TimeoutExpired):
        raise
    except Exception as e:  # noqa: BLE001
        raise _Unprobeable(type(e).__name__) from e


def _nzb_name(raw) -> str | None:
    m = re.search(rb'<meta[^>]*type="name"[^>]*>([^<]+)<', raw)
    return m.group(1).decode("utf-8", "replace").strip() if m else None


OVER_LIMIT = "over the size limit, and our file still plays"


def _heard(row, d: Deps) -> frozenset:
    try:
        return frozenset(d.heard(row["lib_path"])) - {ENG}
    except Exception as e:  # noqa: BLE001  # Plex does not answer: the pick goes on as for an English viewer
        log.warning("substitute %s: what is listened to cannot be read (%s)", row["id"][:8], type(e).__name__)
        return frozenset()


def choose(db, row, d: Deps, apply=True, avoid=frozenset(), only=None) -> dict:
    """`_choose`, except that a background replace nobody waits for (it sets `plex_idle` and is no page open;
    a live rebuild and a swap for a viewer keep the backup order and speed) tries a stored backup over
    the size limit only after the live search found nothing, the smallest first. A file that is whole plays,
    so nothing over the limit is ever taken for an episode (`accept` in `_choose`).
    A release with the language somebody is listening to comes first; without one, English goes on rather than nothing."""
    keep = frozenset() if only or d.heard is None or not row.get("lib_path") else _heard(row, d)
    if keep:  # shortcut: asked once per pick, so a language changed after it, or a second viewer's, gets the best other sound
        res = _choose(db, row, d, apply, avoid, keep=keep)
        if res["ok"]:
            return res
        log.info("substitute %s: no release has the sound being listened to (%s); English is enough now", row["id"][:8], ", ".join(sorted(keep)))
    late = [] if d.plex_idle is not None and not d.page_open and not only and qualify.size_limit(row) else None
    res = _choose(db, row, d, apply, avoid, only, late)
    for _, p in sorted(late or ()) if row.get("state") != "whole" else ():
        if res["ok"] or res.get("unchecked"):
            break  # a provider that did not answer ends the try: a release under the limit may still be good
        was, res = res, _choose(db, row, d, apply, avoid, only=p)
        if not res["ok"] and not res.get("unchecked"):
            res["reason"], res["unsure"] = was["reason"], was.get("unsure")
        res["why"] = dict(Counter(was["why"]) + Counter(res.get("why")))
        res["rejected"] = was["rejected"] + (res.get("rejected") or [])
    return res


WARM_KEY = "alt_ready"
WARM_TTL_S = 2 * 3600  # a prepared alternative nobody needed is dropped after this
STAND_KINDS = ("movie",)  # the files whose first alternative stands imported; episodes wait (one switch)
START_S = 300  # the first minutes of a standing import whose articles are counted (start_missing)
_warm_mu = threading.Lock()
_warm_live: dict = {}  # row id -> Event, set when its warm pick ended


def warm(db, row, d: Deps, avoid=frozenset(), stand=False) -> bool:
    """Import and probe the first good backup of a file with no copy, before a live rebuild needs it (the rebuild's
    pick takes it with `take_warm`). Only the stored backup list: no search and no other NZB download. One per row.
    True when one is ready."""
    id = row["id"]
    with _warm_mu:
        if id in _warm_live:
            return False
    if rec := _one(db, WARM_KEY, id):
        try:
            d.reader.size(rec["remote"])
            return False
        except AltMountNotFound:  # AltMount lost it (a restart): replaced, a viewer does not wait for it
            drop_warm(db, id, d)
        except Exception:  # noqa: BLE001  # no answer says nothing: it stays
            return False
    with _warm_mu:
        if id in _warm_live or _one(db, WARM_KEY, id):
            return False
        ev = _warm_live[id] = threading.Event()
    try:
        failed = {e["nzb"] for e in bk.load(db, row) if bk._tier(e) == 2} if stand else ()  # a refused release never stands in
        for p in bk.paths(db, row):
            if p in failed:
                continue
            res = choose(db, row, d, apply=True, avoid=avoid, only=p)
            if res.get("ok") and res.get("remote"):
                with _warm_mu:
                    if _one(db, WARM_KEY, id):  # the nightly proof was quicker: this import is not needed
                        _refuse_import(db, d, res.get("job"))
                        return True
                    _put(db, WARM_KEY, id, {"remote": res["remote"], "path": p, "job": res.get("job"), "ts": d.clock(),
                                            "title": res.get("name") or res.get("title") or "", "stand": stand,
                                            "nzb_path": row.get("nzb_path")})
                return True
        return False
    finally:
        with _warm_mu:
            _warm_live.pop(id, None)
        ev.set()


def take_warm(db, id, d: Deps, skip=(), wait=0.0):
    """The prepared alternative of row `id` ({remote, path, ...}) or None; it is the caller's from now on. A warm pick that
    is still running is waited for, up to `wait` s (it is the work the caller would start again)."""
    with _warm_mu:
        ev = _warm_live.get(id)
    if ev is not None and wait:
        ev.wait(wait)
    with _warm_mu:
        rec = _one(db, WARM_KEY, id)
        if not rec:
            return None
        _del(db, WARM_KEY, id)
    if rec.get("remote") in skip:
        _refuse_import(db, d, rec.get("job"))
        return None
    try:
        d.reader.size(rec["remote"])
    except Exception:  # noqa: BLE001  # gone from AltMount: the pick goes on its own way
        return None
    return rec


def drop_warm(db, id, d: Deps, older_than=0.0) -> None:
    """A prepared alternative nobody took: its import goes (the play ended, or it is older than `older_than` s).
    A standing one (`prove_backup` keeps it) only goes with `older_than` 0 from `stand_check`."""
    rec = _one(db, WARM_KEY, id)
    if rec and d.clock() - float(rec.get("ts") or 0) >= older_than and not (older_than and rec.get("stand")):
        _del(db, WARM_KEY, id)
        _refuse_import(db, d, rec.get("job"))


TWIN_GONE = "twin_gone:"  # per row: the remote paths of its twins AltMount no longer has


def stands(db, row) -> bool:
    """A first alternative is ready for a gap: the standing import, or two whole twins (identical uploads, imported at their
    own remote paths and read before every backup: no import is waited for; with the file that is three copies). A twin
    the nightly look found gone (`twin_look`) does not count."""
    gone = st.kv_get(db, TWIN_GONE + str(row["id"])) or []
    return bool((_one(db, WARM_KEY, row["id"]) or {}).get("stand")
                or sum(bool(r and n and r not in gone) for r, n in st.twins(row)) >= 2)


def twin_look(db, row, d: Deps) -> None:
    """The size of each twin's import: a 404 means AltMount lost it (it then does not count for `stands` and a standing
    alternative is prepared); no answer changes nothing."""
    gone = list(st.kv_get(db, TWIN_GONE + str(row["id"])) or [])
    for r, n in st.twins(row):
        if not r:
            continue
        try:
            d.reader.size(r)
            gone = [g for g in gone if g != r]
        except AltMountNotFound:
            gone += [r] * (r not in gone)
        except Exception:  # noqa: BLE001
            pass
    st.kv_set(db, TWIN_GONE + str(row["id"]), gone)


def twin_on_own_path(row) -> bool:
    """A twin whose remote path is the row's own: one AltMount path serves one upload, so it reads the same articles."""
    return any(r and r == row.get("remote_path") for r, _ in st.twins_raw(row))


TWIN_JUDGED = ("twin refused", "twin not imported again (ValueError)")  # judged: not tried for 30 days; a fault or a doubt is tried again
TWIN_FAILED = ("twin not imported again (FileNotFoundError)", "twin not imported again (ImportFailed)")  # set aside for 7 days
TWIN_DOUBT_S, TWIN_DOUBT_MAX = 6 * 3600, 14 * 86400  # a twin that looks wrong is refused only when another night says the same


def twin_reimport(db, row, d: Deps) -> str:
    """Import the twin of a row whose twin path is its own again, from the archived NZB (no download), under a name of its
    own, and only when the new file is the right one (its size, its first and last bytes against what is on disk) move the
    row's twin path to it. "": nothing to do; else what happened (`TWIN_JUDGED`: the night does not try it again for 30 days;
    a service stop or an AltMount fault is no judgment). A twin that is not this file (the shared path had hidden it) is
    refused for good, but only when a second try on another night says the same as the first (`twin_doubt:<id>`): it
    leaves the row's twins and the backup list and the reason is kept (`twin_refused:<id>`), so it counts as a copy nowhere."""
    raw_twins = st.twins_raw(row)
    k = next((i for i, (r, n) in enumerate(raw_twins) if r and r == row.get("remote_path") and n), None)
    if k is None or row.get("state") != "offloaded":
        return ""
    raw, path, why = d.read_nzb(raw_twins[k][1]), None, None
    name = f"{qualify.release_name_of(row)}.twin-{qualify.content_key(raw)[:8]}"  # one name per upload: rows of one release share no folder

    def uses(p):
        return bool(db.execute("SELECT 1 FROM files WHERE ? IN (remote_path, twin_remote_path, twin2_remote_path) LIMIT 1", (p,)).fetchone())
    try:
        path = d.importer.import_nzb(raw, name, want_size=int(row["size"]))
        n, size = min(1 << 20, int(row.get("head_len") or 0)), int(row["size"])
        t = min(1 << 20, int(row.get("tail_len") or 0))
        if path == row.get("remote_path") or n <= 0 or not row.get("stub_path"):
            raise ValueError("not a file of its own")
        if int(d.reader.size(path)) != size:
            why = f"its file is {int(d.reader.size(path))} bytes, ours {size}"
        else:
            with open(row["stub_path"], "rb") as f:
                if not (d.reader.read_range(path, 0, n) == os.pread(f.fileno(), n, 0) and (
                        not t or d.reader.read_range(path, size - t, t) == os.pread(f.fileno(), t, size - t))):
                    why = "other first or last bytes than the file's"
    except Exception as e:  # noqa: BLE001  # tried again another night
        if path and path != row.get("remote_path"):
            qualify._drop_import(d.importer, path, uses)
        return f"twin not imported again ({type(e).__name__})"
    key = "twin_doubt:" + str(row["id"])
    if why:
        qualify._drop_import(d.importer, path, uses)
        doubt = st.kv_get(db, key) or {}
        if not (doubt.get("nzb") == raw_twins[k][1] and TWIN_DOUBT_S <= d.clock() - float(doubt.get("ts") or 0) <= TWIN_DOUBT_MAX):
            st.kv_set(db, key, {"nzb": raw_twins[k][1], "why": why, "ts": d.clock()})  # one bad read is no verdict
            return "twin looks wrong, asked again another night"
        gone = raw_twins[k][1]
        done = st.update_if(db, row["id"], "offloaded", **st.twin_fields([t2 for i, t2 in enumerate(raw_twins) if i != k]))
        bk.save(db, row, bk.load(db, row), dead_add=[gone])  # never searched or kept as a backup again
        st.kv_set(db, "twin_refused:" + str(row["id"]), (st.kv_get(db, "twin_refused:" + str(row["id"])) or []) + [
            {"nzb": gone, "why": why, "ts": d.clock()}])
        st.kv_del(db, key)
        st.log_event(db, row["id"], "twin_refused", {"why": why})
        return f"twin refused: {why}" if done else "twin refused, the row changed"
    st.kv_del(db, key)
    raw_twins[k] = (path, raw_twins[k][1])
    done = st.update_if(db, row["id"], "offloaded", **st.twin_fields(raw_twins))
    return "twin imported again" if done else "twin import left: the row changed"


def start_missing(db, row, d: Deps, rec) -> int:
    """How many articles of the first START_S seconds of the standing import no provider has (a few more are counted: first_ids)."""
    from .shortstart import first_ids
    size, pms = int(d.reader.size(rec["remote"])), row.get("play_ms")
    ids = first_ids(d.read_nzb(rec["path"]), size, min(size, size * START_S * 1000 // pms) if pms else size // 20)
    n = d.stat_pool(ids) if ids and d.stat_pool else 0
    return 0 if isinstance(n, str) else int(n)  # a word: too many articles only one provider claims, none gone, it stays


def stand_check(db, row, d: Deps) -> str:
    """The look at a movie's standing import (the first backup that proved, kept imported so a rebuild never waits for an
    import), nightly and at a page open, beside everything else. "": none was needed or it is fine; else what was done. It
    goes when the row changed (swap, undo, a replaced file), AltMount lost it (a restart) or an article of its first minutes is
    gone everywhere; then the next entry is imported in its place (`warm`: the stored list only), without anybody waiting.
    The look is one size read and the STAT of those articles; no bytes are read."""
    id, rec = row["id"], _one(db, WARM_KEY, row["id"])
    if row.get("kind") not in STAND_KINDS or row.get("state") not in ("offloaded", "promoting"):  # a play resumes it as promoting
        if rec and rec.get("stand"):
            drop_warm(db, id, d)
        return ""
    if rec and rec.get("stand"):
        lost = rec.get("nzb_path") != row.get("nzb_path")
        try:
            d.reader.size(rec["remote"])
        except AltMountNotFound:  # AltMount lost it
            lost = True
        except Exception:  # noqa: BLE001  # AltMount does not answer (down tonight): nothing is known, nothing is dropped
            return ""
        if not lost:
            try:
                n = start_missing(db, row, d, rec)
                lost = bool(n)
            except Exception:  # noqa: BLE001  # a provider did not answer: no verdict
                return ""
            if n:  # the plain check that chose it would take it again and import the same NZB: it is refused for this row
                _mark_bad(db, id, rec["path"])
            if not lost:
                with _warm_mu:  # a gap that took it meanwhile (and maybe prepared the next) is not written over
                    if _one(db, WARM_KEY, id) == rec:
                        _put(db, WARM_KEY, id, {**rec, "ts": d.clock()})
                return ""
        with _warm_mu:
            same = _one(db, WARM_KEY, id) == rec
            if same:
                _del(db, WARM_KEY, id)
        if not same:
            return ""  # the gap took it meanwhile: the next one is its to prepare
        _refuse_import(db, d, rec.get("job"))
    elif rec:
        return ""  # a live rebuild's own
    return "moved up" if warm(db, row, d, stand=True) else "none stands"


def stand_sweep(db, d: Deps, states=("offloaded", "promoting")) -> int:
    """Drop the records (and imports) of rows that are gone or no longer offloaded: a deleted row, a swap's old id, a
    build that failed late under its new one. Each night; only the records of this module."""
    n, building = 0, set(journal_all(db))  # a swap being built: its row is not there yet
    for k in list(_all(db, WARM_KEY)):
        row = st.get(db, k)
        if k not in building and (row is None or row.get("state") not in states):
            drop_warm(db, k, d)
            n += 1
    return n


def _choose(db, row, d: Deps, apply=True, avoid=frozenset(), only=None, late=None, keep=()) -> dict:
    """The release to switch to. {"ok": True, "source": "planned"|"unplanned", "nzb", "title",
    "path" (planned only), "dead_planned": bool, "remote" (when it was imported for the probe),
    "facts": what the pick was measured as, "why", "rejected"} or {"ok": False, "reason": str,
    "why", "rejected"}. "why" counts the dropped candidates by reason and "rejected" names
    them ({title, why}), so the caller can say why each one was not taken. `avoid`: message-ids of
    releases a live rebuild already tried and gave up on; none of them is picked again. `only`: the path
    of one backup to prove and nothing else (no search; `prove_backup`)."""
    id = row["id"]
    if apply:
        sweep_imports(db, d)
    local = row.get("state") == "whole"  # a local file the indexers had no exact NZB for
    try:
        own = d.ids_of(d.read_nzb(row["nzb_path"])) if row.get("nzb_path") else None
    except Exception as e:  # noqa: BLE001  # unreadable archive: nothing can be proved disjoint
        return _fail(f"the row's own NZB cannot be read ({type(e).__name__})")
    if not own and not local and not ops.torrent_row(row):  # a torrent has no message-ids
        return _fail("the row's own NZB has no message-ids to compare with")
    own = own or ()
    why: dict = {}
    rejected: list = []
    own = frozenset(own)
    mine = own_facts(row, d) if d.probe else None
    # shortcut: a kept file damaged past its header still passes here; its rebuild then takes the donor's subtitles
    subs_kept = _subs_kept(row, d, mine)
    taken: dict = {}

    def too_big(raw, n=None):
        return _capped(d) and not only and (n or bk.media_bytes(raw) or 0) > d.swap_day_bytes

    def accept(rel, raw):
        """Import the candidate and probe its first bytes beside our own: None, or why not.
        A dry run imports nothing, so it cannot probe: its pick is unproven."""
        if local and row.get("kind") == "episode" and not only and not d.donor and (limit := qualify.size_limit(row)) \
                and (bk.media_bytes(raw) or 0) > limit:
            return OVER_LIMIT
        if too_big(raw):
            return OVER_DAY
        if not apply:
            return None
        title = (rel.title if rel is not None else row.get("release_name")) or "release"
        t0 = time.monotonic()
        no = _accept(title, raw)
        log.info("substitute %s: %s %s in %.0f s", id[:8], title,
                 "taken" if no is None else f"not taken ({no})", time.monotonic() - t0)
        return no

    def _accept(title, raw):
        remote = job = None
        t0 = time.monotonic()
        if nntp_stat.serves_later():  # a proof or a check for the queue; a swap for somebody who waits is not
            pacing.give_way()
        try:
            remote = d.importer.import_nzb(raw, title)
            t_imp = time.monotonic()
            job = _note_import(db, d, remote, id)
            no = name_change(row, remote, d)
            if no:
                _refuse_import(db, d, job)
                return no
            size = int(d.reader.size(remote))
            head = _read_region(d.reader, remote, 0, min(d.probe_len, size), "start")
            t_read = time.monotonic()
            new = {**_probe(d, head), "size": size}
            log.info("substitute %s: %s: import %.0f s, first bytes %.0f s, probe %.0f s", id[:8], title, t_imp - t0,
                     t_read - t_imp, time.monotonic() - t_read)
        except Exception as e:  # noqa: BLE001  # import, read or probe fault, missing segments
            _refuse_import(db, d, job)
            if isinstance(e, _Unprobeable):
                return f"{UNPROBEABLE} ({e})"
            return f"it cannot be imported or read ({type(e).__name__}" + \
                (f": {e.reason})" if isinstance(e, qualify.ImportFailed) else ")")
        no = same_cut(mine, new, d, donor=d.donor, subs_kept=subs_kept, keep=keep)
        if no is None and not d.donor:
            own_path = row.get("lib_path") or row.get("stub_path") or row.get("remote_path")
            no = class_kept(mine, new, os.path.splitext(own_path or "")[1], os.path.splitext(remote)[1])
            if no is None and local:
                no = objects_kept(mine, new)
        if no is not None:
            _refuse_import(db, d, job)
        if no is None:
            taken.update(remote=remote, job=job, facts={
                "run_s": [mine.get("duration_s"), new.get("duration_s")],
                "audio": [_first(mine.get("audio")), _first(new.get("audio"))],
                "subs": [len(mine.get("subs") or []), len(new.get("subs") or [])],
                "height": [mine.get("height"), new.get("height")],
                "width": [mine.get("width"), new.get("width")],
                "size": [mine.get("size"), new.get("size")],
                # what backups.closeness ranks by: the pictures' codec and HDR, the first sound track
                "vcodec": [mine.get("vcodec"), new.get("vcodec")],
                "hdr": [mine.get("hdr"), new.get("hdr")],
                "tracks": [_lead_track(mine), _lead_track(new)]})
        return no

    def stat(raw, what):
        t0 = time.monotonic()
        v = d.stat_raw(raw)
        log.info("substitute %s: articles of %s: %s (%.0f s)", id[:8], what, v, time.monotonic() - t0)
        return v

    dead_planned, planned_ids = False, frozenset()
    bad_paths = bad_releases(db, id)
    bad_ids: frozenset = frozenset()
    for bp in bad_paths:
        try:
            bad_ids |= frozenset(d.ids_of(d.read_nzb(bp)))
        except Exception:  # noqa: BLE001  # an archive that cannot be read excludes nothing
            pass
    # the row's backups in order (backups.py; nzb_path2 leads), each proved on the spot, before any search
    entries = bk.load(db, row)
    named = {e["nzb"]: e.get("diff") or {} for e in entries}
    no_good = {e["nzb"]: bk.refused(e) for e in entries}
    listed = [only] if only else [e["nzb"] for e in entries]
    for i, p2 in enumerate(listed):
        what = "the planned alternative" if i == 0 else f"backup {i + 1}"

        def refuse(no, mark=True):
            why[no] = why.get(no, 0) + 1
            rejected.append({"title": what, "why": no})
            if mark and no.startswith(DURABLE_REFUSALS):
                _mark_bad(db, id, p2)
                bk.set_proof(db, row, p2, {"ok": False, "why": no, "durable": True})
        try:
            raw = d.read_nzb(p2)
            ids = d.ids_of(raw)
        except Exception:  # noqa: BLE001
            continue
        if p2 in bad_paths:
            refuse("failed its proof before", mark=False)  # it was taken before and failed its whole-file proof
            continue
        if not ids or ids & own:
            continue  # no ids, or the same upload: not an alternative
        planned_ids |= ids
        if too_big(raw, named.get(p2, {}).get("bytes")):
            refuse(OVER_DAY, mark=False)
            continue
        if late is not None and (n := named.get(p2, {}).get("bytes") or bk.media_bytes(raw)) \
                and n > qualify.size_limit(row):
            late.append((n, p2))  # over the size limit: `choose` comes back to it after the live search
            continue
        if ids & avoid:
            refuse("tried live already", mark=False)  # a live rebuild tried it and gave up on it
        elif no_good.get(p2) and not only and not d.donor and d.plex_idle is not None:
            refuse(no_good[p2], mark=False)  # not imported again for a swap nobody waits for
        elif d.probe and not d.donor and _other_res(nzb_named_resolution(raw), qualify.source_resolution(row)):
            # same_cut would refuse it after its import (12-13 L smoke: 11 s while a viewer waited)
            refuse("another resolution by its name", mark=False)
        elif (only or d.plex_idle is not None) and not d.donor and qualify.picture_kept(SimpleNamespace(
                title=named.get(p2, {}).get("title") or _nzb_name(raw),
                size=named.get(p2, {}).get("bytes") or bk.media_bytes(raw)), row) is False:
            refuse("a noticeably smaller picture than ours by its size", mark=False)  # only a waiting viewer gets it
        else:
            if d.donor and d.probe and apply:  # a viewer waits: the articles are checked while the import runs
                lane = nntp_stat.serves_later()  # a thread of its own does not inherit the lane

                def _stat():
                    with nntp_stat.later() if lane else contextlib.nullcontext():
                        return stat(raw, what)
                with ThreadPoolExecutor(1) as ex:
                    fut = ex.submit(_stat)
                    no = accept(None, raw)
                v = fut.result()
                if v != "ok":  # imported for nothing: its articles are gone or unchecked
                    if taken:
                        _refuse_import(db, d, taken.get("job"))
                        taken.clear()
                    no = None
            else:
                v = stat(raw, what)
                no = accept(None, raw) if v == "ok" and d.probe else None
            if v == "ok" and no is None:
                return {"ok": True, "source": "planned", "nzb": raw, "path": p2,
                        "title": row.get("release_name") or "", "dead_planned": False,
                        "name": named.get(p2, {}).get("title") or _nzb_name(raw),
                        "why": why, "rejected": rejected, **taken}
            if v == "unchecked":
                return _fail(f"{what} could not be checked (a provider did "
                             "not answer); leaving the player alone", unchecked=True)
            refuse(no or "articles gone")  # its articles are gone, or it is not the same cut
    dead_planned = bool(listed)
    if only:
        return _fail("the backup is not usable", why=why, rejected=rejected)
    # unplanned: ask the indexers
    # a search that skips releases a live rebuild gave up on has its own cooldown: its miss says
    # nothing of those releases, which a whole-file swap may still take (12-13 LT2: both refused
    # by the rebuild, then the background replace was told "found nothing recently")
    # the same for a search that also wants the language somebody listens to: English is asked for right after it
    key = f"substitute_search:{id}" + (":avoid" if avoid else "") + (":heard" if keep else "")
    last = st.kv_get(db, key)
    if last and d.clock() - float(last) < d.cooldown_s:
        return _fail("a live search for this row found nothing recently; not asking again yet",
                     why=why, rejected=rejected)
    st.kv_set(db, key, d.clock())

    def soon():
        """The search could not be done or checked: that is no miss, so it may be tried again
        after SEARCH_FAULT_RETRY_S, not after the whole cooldown."""
        st.kv_set(db, key, d.clock() - max(0.0, d.cooldown_s - SEARCH_FAULT_RETRY_S))

    def verify(raw):
        v = stat(raw, "a candidate")
        return True if v == "ok" else (False if v == "missing" else None)

    kw = {}
    if d.fit is not None:
        kw["fit"] = d.fit(accept=accept if d.probe else None,
                          hdr=bool(mine["hdr"]) if mine and mine.get("hdr") is not None else None)
    if local and not d.donor:  # nothing to repair and nobody waits: our file is complete and stays
        kw["max_gone"] = MAX_GONE_WHOLE
    try:
        sc = d.score(row, d.indexers, frozenset(own | planned_ids | bad_ids | avoid), stop_at=1, verify=verify, **kw)
    except Exception as e:  # noqa: BLE001  # no indexer answered, or any other fault
        soon()
        return _fail(f"live search failed ({type(e).__name__}); leaving the player alone",
                     why=why, rejected=rejected)
    for k, n in (sc.get("why") or {}).items():
        why[k] = why.get(k, 0) + n
    rejected += list(sc.get("rejected") or [])[:MAX_NAMED]
    cand = sc.get("candidate")
    if not cand:
        if sc.get("unsure"):
            soon()
        return _fail(f"no usable release found: {sc.get('note')}", unsure=bool(sc.get("unsure")),
                     why=why, rejected=rejected)
    st.kv_set(db, key, 0)  # found one: the cooldown is for misses
    return {"ok": True, "source": "unplanned", "nzb": cand["nzb"], "title": cand["title"],
            "resolution": cand.get("resolution"), "path": None, "dead_planned": dead_planned,
            "why": why, "rejected": rejected, **taken}


def bad_releases(db, id) -> list:
    """The archived NZBs of the releases that were taken for this row and failed their whole-file
    proof: they are not picked again."""
    v = st.kv_get(db, f"{BAD_KEY}:{id}")
    return [p for p in v if isinstance(p, str)] if isinstance(v, list) else []


def _mark_bad(db, id, path) -> None:
    if path:
        have = [p for p in bad_releases(db, id) if p != path]
        st.kv_set(db, f"{BAD_KEY}:{id}", (have + [path])[-BAD_MAX:])


def prove_backup(db, row, d: Deps, path) -> dict:
    """The proof of one backup that needs no GPU: the same checks a swap makes (the NZB's articles
    on every provider, an import, the first bytes probed beside our own, same_cut), then a small read
    at the middle and at the end, and with `d.spot_check` a few articles from each provider by their checksum
    ("crc": true, without which shortstart.copies does not count it). Result {"ok", "why", "durable",
    "facts" (durations, tracks, picture and size of both: what a rebuild starts from), "spots": [offsets
    read]}. It does not show that the audio, the encode or the bytes a rebuild writes are right. The import is removed again; the row
    and its files are not touched, and a failure only moves the entry down (backups.set_proof)."""
    raw, keep_import = b"", False
    try:
        size = bk.film_size(row, bk.load(db, row), path)  # not on record before the first import: the subjects' counts wait for it
        gap = usenet_read.nzb_gap(raw := d.read_nzb(path), size, counts=bool(size)) if d.spot_check else ""
    except (OSError, EOFError):
        gap = ""  # choose says what is wrong with it
    if gap:
        return {"ok": False, "why": gap, "durable": gap != usenet_read.SMALLER}
    res = choose(db, row, d, apply=True, only=path)
    if res.get("unchecked"):
        raise OSError(res["reason"])  # a provider that did not answer is no verdict on the backup
    if not res.get("ok"):
        no = res.get("reason") or ""
        for r in res.get("rejected") or ():
            no = r.get("why") or no
        return {"ok": False, "why": no, "durable": no.startswith(DURABLE_REFUSALS)}
    try:
        size = int(d.reader.size(res["remote"]))
        spots = [0]
        for at in (size // 2, max(0, size - bk.SPOT_LEN)):
            _read_region(d.reader, res["remote"], at, min(bk.SPOT_LEN, size - at), "backup proof")
            spots.append(at)
        if d.spot_check and (bad := usenet_read.nzb_gap(raw, size) or d.spot_check(raw, size)):
            return {"ok": False, "why": bad, "durable": False}
        ok = {"ok": True, "crc": bool(d.spot_check), "facts": res.get("facts"), "spots": spots, "framing": os.path.splitext(res["remote"])[1],
              "remote": res["remote"], "job": res.get("job")}
        with _warm_mu:  # the first good entry of a movie stays imported: a rebuild takes it (take_warm) and never waits for an import
            if row.get("kind") in STAND_KINDS and row.get("state") == "offloaded" and not _one(db, WARM_KEY, row["id"]):
                _put(db, WARM_KEY, row["id"], {"remote": res["remote"], "path": path, "job": res.get("job"), "ts": d.clock(),
                                               "title": res.get("name") or res.get("title") or "", "stand": True,
                                               "nzb_path": row.get("nzb_path")})
                keep_import = True
        return ok
    except usenet_read.CannotTell as e:  # a provider did not answer the spot check
        raise OSError(str(e)) from None
    except Exception as e:  # noqa: BLE001  # an unreadable stretch is no durable verdict
        return {"ok": False, "why": f"a stretch cannot be read ({type(e).__name__})", "durable": False}
    finally:
        if not keep_import:
            _refuse_import(db, d, res.get("job"))


def _capped(d: Deps) -> bool:
    """Does a new copy ask for room in the day's limit? Somebody who waits for a picture (a stream, a page open) never does."""
    return d.swap_day_bytes is not None and d.plex_idle is not None and not d.page_open  # no plex_idle: a viewer's live switch


def _swap_room(db, d: Deps, n, take=False) -> bool:
    """Does a new copy of `n` bytes fit in the last 24 h's cap? `take` books it."""
    return not _capped(d) or copy_room(db, n, d.swap_day_bytes, d.clock(), take)


def day_bytes(e) -> int:
    """How much all new copies together may download in 24 h."""
    return int(float(e.get("TIERING_SWAP_GB_PER_DAY") or 100) * 1e9)


def copy_room(db, n, cap, now, take=False) -> bool | None:
    """None: more than a whole day's `cap`."""
    fits = False

    def book(cur):
        nonlocal fits
        rows = [e for e in cur or [] if e[0] > now - 86400 and e[1] != 300_000_000]  # not version 99's proof bookings
        fits = sum(e[1] for e in rows) + n <= cap
        return rows + [[now, n]] if take and fits else rows
    st.kv_update(db, "swap_bytes", book)
    return fits if n <= cap else None


def first(db, now) -> int:
    """Bytes of the day's limit that go before a better copy: lost files that wait, cue-aligned ends (Runner._spawn_short)."""
    from .redownload import waiting
    at, ends = st.kv_get(db, "ends_wait") or (0, 0)
    return waiting(db) + (ends if now - at < 86400 else 0)


def copy_unbook(db, n, since) -> None:
    """Give back a booking whose download did not happen (the newest one of that size since then)."""
    def drop(cur):
        rows = list(cur or [])
        for k in range(len(rows) - 1, -1, -1):
            if rows[k][1] == n and rows[k][0] >= since:
                del rows[k]
                break
        return rows
    st.kv_update(db, "swap_bytes", drop)


def _defer_until(db, id, reason, d: Deps, n=0) -> None:
    """Remember a deferral: the row is not tried again (no import, no fetch) for DEFER_S. `n`: the bytes it had no room for."""
    st.kv_set(db, f"substitute_defer:{id}", {"until": d.clock() + DEFER_S, "reason": reason, "bytes": n})


def _swap_size(db, row, d: Deps) -> int:
    """What a swap will download: the new file once, whole (the start now, the rest for its hashes). That of the first backup
    on the list a day has room for, else of the smallest one, else taken to be ours."""
    known = [n for e in bk.load(db, row) if (n := (e.get("diff") or {}).get("bytes"))]
    return next((n for n in known if d.swap_day_bytes is None or n <= d.swap_day_bytes),
                min(known, default=int(row.get("size") or 0)))


def _deferred(db, id, d: Deps) -> str | None:
    v = st.kv_get(db, f"substitute_defer:{id}")
    if isinstance(v, dict) and d.clock() < float(v.get("until") or 0):
        return v.get("reason")
    return None


def _discard_import(db, d: Deps, remote) -> None:
    """The release imported at `remote` was not made a row's file: remove the import again
    (only the ones this code recorded, and never a path a row uses)."""
    try:
        for j, r in list(_imports(db).items()):
            if r.get("remote") == remote:
                _refuse_import(db, d, j)
    except Exception as e:  # noqa: BLE001
        log.warning("substitute: import not removed (%s)", type(e).__name__)


def _drop_pick(db, d: Deps, pick) -> None:
    """The import choose() made for `pick` is not built: it goes, by its own job only (the one a
    build inside the row's lock made of the same release stays, as does any a row holds)."""
    try:
        _refuse_import(db, d, pick.get("job"))
    except Exception as e:  # noqa: BLE001
        log.warning("substitute: import not removed (%s)", type(e).__name__)


def _read_piece(reader, remote, off, n, what):
    raw = reader.read_range(remote, off, n)
    if len(raw) != n:
        raise ops.OpsError(f"short read of the {what} at {off}")
    if has_zero_run(raw):
        raise ops.OpsError(f"the {what} of the new release holds missing segments")
    return raw


def _read_region(reader, remote, off, n, what):
    """Read n bytes into memory. Only for the probe, which is small (probe_len)."""
    out, got = [], 0
    while got < n:
        k = min(ops.CHUNK, n - got)
        out.append(_read_piece(reader, remote, off + got, k, what))
        got += k
    return b"".join(out)


def _pwrite_all(fd, buf, off):
    """pwrite may write fewer bytes than asked (Linux caps one call near 2 GiB): loop."""
    view, done = memoryview(buf), 0
    while done < len(view):
        done += os.pwrite(fd, view[done:], off + done)


class _Stopping(Exception):
    """The runner is stopping (STOP set) while a swap fetches: it rolls back and is deferred."""


def _write_region(reader, remote, fd, off, n, what):
    """Copy remote[off:off+n] into the stub one piece at a time; return its BLAKE3 hex."""
    h, got = blake3.blake3(), 0
    while got < n:
        if STOP.is_set():  # a shutdown ends the fetch at the next piece, not at the supervisor's kill
            raise _Stopping()
        raw = _read_piece(reader, remote, off + got, min(ops.CHUNK, n - got), what)
        _pwrite_all(fd, raw, off + got)
        h.update(raw)
        got += len(raw)
    return h.hexdigest()


def _hash_region(path, off, n):
    """BLAKE3 hex of path[off:off+n], read back from disk one piece at a time."""
    h, got = blake3.blake3(), 0
    fd = os.open(path, os.O_RDONLY)
    try:
        while got < n:
            raw = os.pread(fd, min(ops.CHUNK, n - got), off + got)
            if not raw:
                break
            h.update(raw)
            got += len(raw)
    finally:
        os.close(fd)
    return h.hexdigest()


def fetch_seams(reader, remote, stub, size, head_len, tail_len, room=None) -> dict:
    """The bytes from the local head to the next video cue and from the last cue to the local tail, fetched into a stub
    that has only head and tail: an offload leaves them on disk (ops.seam_cut), because a lost stretch is rebuilt from
    one cue to another. {}: the file has no such cut, and its whole middle stays as it is. `room(n)` books them, or refuses."""
    cut = ops.seam_cut(stub, size, head_len, tail_len)
    parts = [(head_len, cut[0] - head_len), (cut[1], size - tail_len - cut[1])] if cut else []
    if not cut or sum(n for _off, n in parts) > SEAMS_MAX:
        return {}
    if room is not None and not room(sum(n for _off, n in parts)):
        raise ops.OpsError("no room tonight")
    fd = os.open(stub, os.O_WRONLY)
    try:
        sums = [_write_region(reader, remote, fd, off, n, "bytes beside a video cue") for off, n in parts]
        os.fsync(fd)
    finally:
        os.close(fd)
    if [_hash_region(stub, off, n) for off, n in parts] != sums:
        raise ops.OpsError("the stub on disk does not match what was written")
    return {"punch_lo": cut[0], "punch_hi": cut[1], "seams_b3": ops.seams_b3(stub, size, head_len, tail_len, *cut)}


def add_seams(db, id, reader, manifest_dir, room=None) -> ops.Result:
    """fetch_seams for an offloaded row that came in without them. The stub has a hole there, tierfs reads the middle of
    a row at rest from the remote, and the row changes last: a crash or a reader on the way finds the row as it was."""
    from . import livestitch

    def no(why):
        return ops.Result(False, row and row["state"], 7, why)
    with ops._id_lock(db, id) as mine:
        row = st.get(db, id)
        if not mine or row is None or row["state"] != "offloaded" or row.get("punch_lo") is not None:
            return no("the row is busy, or needs none")
        stub, size, ends = row["stub_path"], row["size"], (row["head_len"], row["tail_len"])
        if os.path.exists(ops.fill_path(manifest_dir, id)) or livestitch.load_state(stub, id):
            return no("a promote or a live rebuild left its state")  # its middle is partly on disk, maybe rebuilt
        try:
            s = os.lstat(stub)
            if not stat.S_ISREG(s.st_mode) or (s.st_nlink, s.st_size) != (1, size):
                return no("the stub is not the one that was made")
            try:
                facts = fetch_seams(reader, row["remote_path"], stub, size, *ends, room)
            finally:
                os.utime(stub, ns=(s.st_atime_ns, row["mtime_ns"] or s.st_mtime_ns))
        except Exception as e:  # noqa: BLE001  # remote faults, missing segments, disk faults: the row plays as before
            return no(f"not fetched ({type(e).__name__}: {e})")
        if not facts:
            return no("no cue-aligned cut")
        if not st.update_if(db, id, "offloaded", **facts):
            return no("the row moved on")
        n = size - sum(ends) - (facts["punch_hi"] - facts["punch_lo"])
        st.log_event(db, id, "seams_added", {"bytes": n})
        return ops.Result(True, "offloaded", 7, f"{n / 1e6:.0f} MB beside the video cues are on disk now")


def build(db, row, pick, d: Deps, *, apply=True) -> ops.Result:
    """Import the chosen release and make it the row's file. Holds the old id's lock."""
    id = row["id"]
    with ops._id_lock(db, id) as mine:
        if not mine:
            _drop_pick(db, d, pick)
            return ops.Result(False, row["state"], int(row.get("step") or 0), ops._BUSY)
        return _build(db, id, pick, d)


def born_hash() -> bool:
    """A born-offloaded row is hashed (a whole read of its middle from usenet) only when asked."""
    return os.environ.get("TIERING_BORN_HASH") == "1"


def _probed_ms(d, remote, size):
    """A born import has no play time yet: the new file's own, from its first bytes; None if unread."""
    if not d.probe:
        return None
    try:
        s = d.probe(_read_region(d.reader, remote, 0, min(d.probe_len, size), "start")).get("duration_s")
    except Exception:  # noqa: BLE001  # a probe fault only costs the 20 % fallback
        return None
    return int(s * 1000) if s else None


def _build(db, id, pick, d: Deps, born=None, nohash=False) -> ops.Result:
    """`born` ({"dir": the movie's share folder, "row": its facts}): an import with no old row.
    `id` is then the new row's own id, and the file is linked into the folder, not swapped in.
    `nohash`: an ordinary swap that never reads the middle (an upgrade): the original is kept
    for the grace days instead of a sha256 (TIERING_BORN_HASH=1 turns it off)."""
    upgrade = nohash and not born  # meant to differ from the old file in quality or cut, whatever TIERING_BORN_HASH says
    nohash = nohash and not born and not born_hash()
    row = born["row"] if born else st.get(db, id)
    if not born and (row is None or row["state"] not in ("offloaded", "failed", "whole")):
        _drop_pick(db, d, pick)  # a promote or another swap came first
        return ops.Result(False, row and row["state"], 0, "row cannot be substituted now")
    state = row["state"] if not born else "failed"
    local = state == "whole"

    # the remote path of an import this build is responsible for: the one choose() made for the probe
    # from the start, so a build that ends before its first read removes it too
    imported = [pick["remote"]] if pick.get("remote") else []

    def fail(reason, **detail):
        log.error("%s: substitute: %s", id, reason)
        st.log_event(db, id, "substitute_failed", {"reason": reason, **detail})
        for r in imported:
            _discard_import(db, d, r)
        if reason in (LOCAL_OPEN, READS_SPENT, STOPPED):
            _defer_until(db, id, reason, d)
        return ops.Result(False, state, int(row.get("step") or 0), reason)

    def bad_release(reason):
        _mark_bad(db, id, nzb_path)  # this release is not picked again for this row
        return fail(reason)

    share, old_stub = row.get("lib_path"), row.get("stub_path")
    if born:
        share = os.path.join(born["dir"], ".born")  # stands for the file name that is not known yet
    elif not share or not (old_stub or local):
        return fail("row is missing facts needed to substitute")
    lib, why = ops._resolve_lib(born["dir"] if born else share, d.path_map)  # no file yet: its folder says the disk
    if why:
        return fail(why)
    if born:
        lib = os.path.join(lib, os.path.basename(share))
    old_ino = osize = held = None
    if born:
        old_name = None
    elif local:
        # A plain local file: renamed to a hold, never written to, so other names it has (a torrent
        # that still seeds it from the download folder) keep their data.
        try:
            ls = os.lstat(lib)
        except OSError as e:
            return fail(f"the local file cannot be read ({type(e).__name__})")
        if not stat.S_ISREG(ls.st_mode):
            return fail("L is not a plain file; not touching it")
        old_ino, osize = ls.st_ino, ls.st_size
        old_name = None
        if _local_open(lib, d):
            return fail(LOCAL_OPEN)  # a reader holds it: nothing is fetched or hashed now
    else:
        if not os.path.islink(lib) or os.path.basename(os.readlink(lib)) != os.path.basename(old_stub):
            return fail("L is not the tierfs symlink of this row; not touching it")
        old_name = os.path.basename(old_stub)
    stub_root, why = ops._pick_stub_root(lib, None)
    if why:
        return fail(why)
    if local:
        held = os.path.join(stub_root, f"{id}{HOLD}")
        if os.path.lexists(held):
            return fail("the hold for this original is taken; not touching it")
    title = pick["title"] or row.get("release_name") or "release"
    st.log_event(db, id, "substitute_start", {"source": pick["source"], "title": title})
    nzb_path = pick["path"] or d.archive(pick["nzb"], title)
    keep2 = {"nzb_path2": d.archive(*d.backup)} if d.backup else {}
    try:
        remote = pick.get("remote")
        if not remote:
            remote = d.importer.import_nzb(pick["nzb"], title)
            _note_import(db, d, remote, id)
            imported.append(remote)
        size = int(d.reader.size(remote))
        pms = row.get("play_ms") or _probed_ms(d, remote, size)
        frac = d.head_frac if d.head_frac is not None else ops.head_share(pms, d.head_min_s)
        lay = ops.plan_layout(share, size, frac)  # also for a fully remote file: the nightly cut shortens it, after its gate
        if d.small:  # the day's booking counts this, never the head of minutes
            from . import stitch
            try:
                lay = ops.plan_layout(share, size, ops.small_head(stitch.RangeFile(
                    lambda off, n: _read_region(d.reader, remote, off, n, "index"), size), pms) / size)
            except (ValueError, stitch.Unsupported) as e:
                return fail(f"{NOT_SMALL}: {e}")
    except Exception as e:  # noqa: BLE001  # import, size, layout, remote faults
        return fail(f"the new release cannot be imported or read ({type(e).__name__}: {e})")
    if d.backup and not pms:  # the day's booking counts a head of minutes, not a fifth of the file
        return fail("the play time is unknown: a short start cannot be sized")
    ext = os.path.splitext(remote)[1]
    if (born or nohash) and ext.lower() != ".mkv":
        return fail(f"the imported file is {ext or 'unnamed'}, not .mkv")
    name = ops._restore_name(remote, lib, not born)
    bad = ops._restore_name_ok(name, lib)
    if bad:
        return bad_release(bad)
    no = None if born else name_change(row, remote, d)
    if no:
        return bad_release(no)
    new_lib = os.path.join(os.path.dirname(lib), name)
    new_share = os.path.join(os.path.dirname(share), name)
    if new_lib != lib and os.path.lexists(new_lib):
        return fail(f"{name} already exists beside L; not overwriting")

    if born or nohash:  # before the head is fetched: a release no rebuild can fill costs its index and a few samples only
        from . import stitch
        faults = []

        def read(off, n):
            try:
                if STOP.is_set():
                    raise _Stopping()
                return _read_piece(d.reader, remote, off, n, "index or a sample")
            except Exception as e:  # noqa: BLE001  # noted: the checks take a failed read for a bad file
                faults.append(e)
                raise
        try:
            why = stitch.rebuild_blockers(stitch.RangeFile(read, size))
            if faults:
                raise faults[0]
        except _Stopping:
            return fail(STOPPED)
        except Exception as e:  # noqa: BLE001  # remote faults, missing segments: asked again later
            return fail(f"the new release cannot be imported or read ({type(e).__name__}: {e})")
        if why:
            return fail(f"cannot be rebuilt from another release ({why})")
    avi = lib.lower().endswith(".avi")
    episode = upgrade and (row.get("kind") == "episode" or avi)  # an .avi film too: another master, often with subtitle files beside it
    if episode:  # on the release's first bytes, before the rest is fetched
        mine = own_facts(row, d)
        try:
            new = {**_probe(d, _read_region(d.reader, remote, 0, min(d.probe_len, size), "start")), "size": size}
        except Exception as e:  # noqa: BLE001  # remote faults, missing segments: asked again later
            return fail(f"the new release cannot be imported or read ({type(e).__name__}: {e})")
        # by its name too: the show's 2160p tag asked for it as that
        why = (avi_why if avi and 2160 not in (new.get("res"), parse_resolution(title)) else uhd_why)(mine, new, d)
        if avi and not why and row.get("kind") == "episode" and parse_resolution(title) != 2160 and (new.get("vcodec"), new.get("res")) != ("hevc", 1080):
            why = f"its picture is {new.get('vcodec') or '?'} {new.get('res') or '?'}, not HEVC 1080"
        if why:
            return fail(f"{UNFIT}: {why}")
    elif upgrade and row.get("kind") == "movie" and d.probe:  # the bar of proof (a), before the swap: after it a miss costs an undo and a halt
        from . import swapproof
        mine = own_facts(row, d)
        try:
            new = _probe(d, _read_region(d.reader, remote, 0, min(d.probe_len, size), "start"))
        except Exception as e:  # noqa: BLE001  # remote faults, missing segments: asked again later
            return fail(f"the new release cannot be imported or read ({type(e).__name__}: {e})")
        why = mine.get("duration_s") and swapproof.compare(mine, new, d)  # ours unread: no refusal, proof (a) is asked as before
        if why:
            return fail(f"{OTHER_FILM}: {why}")
    nid = id if born else ops.new_id(db)
    stub = os.path.join(stub_root, f"{nid}{ext}")
    target = os.path.join(d.tierfs_mount, f"{nid}{ext}") if d.tierfs_mount else stub
    dead = None if born else f"{DEAD_PREFIX}{id}-{os.path.basename(share)}"
    rec = {"op": "swap", "phase": "prepared", "old": None if born else id, "nid": nid,
           "lib": None if born else lib, "born": bool(born), "nohash": nohash,
           "new_lib": new_lib, "share": None if born else share, "new_share": new_share,
           "old_name": old_name, "target": target, "stub": stub, "ext": ext,
           "local": local, "held": held, "old_ino": old_ino, "osize": osize,
           "remote": remote, "name": name, "size": size, "source": pick["source"],
           "nzb_path": nzb_path, "old_nzb": row.get("nzb_path"),
           "old_nzb2": row.get("nzb_path2"), "old_state": state, "old_note": row.get("restore_note"),
           "dead": dead and os.path.join(os.path.dirname(share), dead), "ts": d.clock(),
           "watch": _watch_snapshot(d, row)}
    # booked now; `read` is what stays booked when the build is undone
    rec["read"] = lay.head_len + lay.tail_len + (SMALL_MORE if d.small else 0)
    if pick["source"] != "born":
        rec["booked"] = size if _capped(d) else 0  # the start now, the rest for its hashes
        if not _swap_room(db, d, size, take=True):
            res = fail(READS_SPENT)
            _defer_until(db, id, READS_SPENT, d, size)
            return res
    else:  # by hand or for born_batch; the swap queue has no cap here, it books its own
        rec["booked"] = 0 if d.swap_day_bytes is None else rec["read"]
        if rec["booked"] and not copy_room(db, rec["booked"], d.swap_day_bytes - first(db, rec["ts"]), d.clock(), take=True):
            return fail(NO_ROOM)
    d.fetched = True
    # the journal comes first: a crash from here on is rolled back or forward by recover_swaps
    journal_put(db, rec)
    try:
        fd = os.open(stub, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            os.ftruncate(fd, size)
            # shortcut: the head is fetched in one go and a fault restarts from byte 0, so the
            # fetch is wasted up to head_len; write it in resumable pieces when a 14 GB head fails often
            head_b3 = _write_region(d.reader, remote, fd, 0, lay.head_len, "head")
            tail_b3 = _write_region(d.reader, remote, fd, size - lay.tail_len, lay.tail_len, "tail")
            os.fsync(fd)
        finally:
            os.close(fd)
        # the stub on disk, not the buffers, is what viewers are served: read it back
        if (_hash_region(stub, 0, lay.head_len) != head_b3
                or _hash_region(stub, size - lay.tail_len, lay.tail_len) != tail_b3):
            raise ops.OpsError("the stub on disk does not match what was written")
        if d.probe and not born and not upgrade:  # the written head is what viewers get: probe it as _accept did
            with open(stub, "rb") as f:
                head = f.read(min(d.probe_len, lay.head_len))
            mine = own_facts(row, d)
            new = {**_probe(d, head), "size": size}
            no = same_cut(mine, new, d, donor=d.donor, subs_kept=_subs_kept(row, d, mine))
            if no is None and not d.donor:
                own_path = row.get("lib_path") or row.get("stub_path") or row.get("remote_path")
                no = class_kept(mine, new, os.path.splitext(own_path or "")[1], os.path.splitext(remote)[1])
            if no is not None:
                raise _WrongBytes("the first bytes written to the stub are not what was probed "
                                  f"from the remote: {no}")
        if born or nohash:  # the stub's head and tail are what a rebuild reads: it must be one it can fill
            why = stitch.rebuild_blockers(stub, middle=False)
            if why:
                raise ops.OpsError(f"cannot be rebuilt from another release ({why})")
        why = None
        if episode:
            from . import classgate
            why = classgate.file_why(stub) or _same_sound(row, lib if local else old_stub, stub, mine, new, d)
        seams = {} if why else fetch_seams(d.reader, remote, stub, size, lay.head_len, lay.tail_len)
        sst = os.stat(stub)
    except Exception as e:  # noqa: BLE001  # remote faults, missing segments, disk faults
        _rollback_prepared(db, rec, d)
        if isinstance(e, _Stopping):
            return fail(STOPPED)  # not a try and not a bad release
        if isinstance(e, _Unprobeable):
            return bad_release(f"the first bytes written to the stub cannot be probed ({e})")
        if isinstance(e, _WrongBytes):
            return bad_release(str(e))  # the upload or its assembly serves wrong bytes
        return fail(f"the new release cannot be imported or read ({type(e).__name__}: {e})")
    if why:
        _rollback_prepared(db, rec, d)
        return fail(f"{UNFIT}: {why}")
    keep = {k: row.get(k) for k in ("title", "year", "imdb_id", "tvdb_id", "season", "episode",
                                    "kind", "is4k", "rating_key", "play_ms")}
    keep["play_ms"] = keep["play_ms"] or pms
    if d.small:
        from . import shortstart
        part = {**keep, "id": nid, "state": "offloaded", "lib_path": new_share, "stub_path": stub, "remote_path": remote,
                "size": size, "head_len": lay.head_len, "tail_len": lay.tail_len, "nzb_path": nzb_path, "release_name": title}
        try:
            why = shortstart.gather(db, part, d) if seams else "no cue-aligned cut"
        except Exception as e:  # noqa: BLE001  # no NZBs left today, or a search site or provider did not answer
            why = f"{type(e).__name__}: {e}"
        was = _one(db, WARM_KEY, id)
        if not why and was and was.get("stand") and not _one(db, WARM_KEY, nid):  # the standing import goes with the file
            _put(db, WARM_KEY, nid, {**was, "nzb_path": nzb_path})
            _del(db, WARM_KEY, id)
        if not why and part["kind"] in STAND_KINDS and not (_one(db, WARM_KEY, nid) or {}).get("stand"):
            why = "no alternative stands imported yet (the nightly proof makes it; the file goes fully remote once it does)"
        if why:
            drop_warm(db, nid, d)
            _rollback_prepared(db, rec, d)
            return fail(why if why == LOCAL_OPEN else f"{NOT_SMALL}: {why}")
        keep2 = {"nzb_path2": bk.load(db, part)[0]["nzb"]}
    manifest = {"v": 1, "id": nid, "ext": ext, "size": size, "mtime_ns": sst.st_mtime_ns,
                "head_len": lay.head_len, "tail_len": lay.tail_len, "stub_path": stub,
                "remote_path": remote, "head_b3": head_b3,
                "tail_b3": tail_b3, "chunk_size": ops.CHUNK_SIZE,
                "pending": True}
    from . import stitch as _sx
    manifest.update(_sx.cue_keys(stub, lay.head_len, ops.CHUNK_SIZE, size - lay.tail_len))
    manifest.update({"small": True} if d.small else ops.short_mark(pms, size, lay.head_len))
    if born or nohash:
        manifest["born"] = True  # the runner leaves its hash build to TIERING_BORN_HASH
    ops.write_manifest(d.manifest_dir, manifest)
    st.upsert(db, {"id": nid, "lib_path": None, "stub_path": stub, "remote_path": remote,
                   "size": size, "mtime_ns": sst.st_mtime_ns, "head_len": lay.head_len,
                   "tail_len": lay.tail_len, "head_b3": manifest["head_b3"],
                   "tail_b3": manifest["tail_b3"], "dev": sst.st_dev, "ino": sst.st_ino,
                   "nzb_path": nzb_path, "release_name": title, "state": "offloaded", "step": 0,
                   **keep, **keep2, **seams})
    if d.tierfs_mount and not ops._wait_for(lambda: ops._mount_serves(target, size), d.mount_wait):
        _rollback_prepared(db, rec, d)
        return fail("tierfs did not serve the new entry in time")
    if local and not nohash:
        # a local original has no fault: it is moved out of L only for a substitute that is
        # proven. The whole file is read now (L keeps serving the local copy meanwhile); a zero
        # run, a short read or a spent read budget leaves L and the local file as they were
        out: dict = {}
        rec["read"] = size
        journal_put(db, rec)
        if hash_build(db, nid, d, out=out) is not True:
            _rollback_prepared(db, rec, d)
            if out.get("kind") == "cap":
                return fail(READS_SPENT)
            if out.get("kind") == "stop":
                return fail(STOPPED)
            if out.get("kind") == "busy":
                return fail(LOCAL_OPEN)  # deferred like an open reader: no try, no bad release
            msg = "the substitute could not be read whole and proven; the local file stays"
            if out.get("kind") == "proof":
                return bad_release(msg)  # the release itself is bad: not picked again
            return fail(msg)  # None without a kind (retired, built elsewhere) is no failed proof
    cur = st.get(db, nid)
    if cur is None or cur["state"] != "offloaded":
        # retired while it was imported or read (never linked over L for it)
        _rollback_prepared(db, rec, d)
        return fail("the new release's record was retired before the swap; nothing was switched")
    if local and _local_open(lib, d):
        # someone opened L while the substitute was fetched and hashed: another encode under
        # an open reader would break its next seek or reopen. L is untouched; try again later.
        _rollback_prepared(db, rec, d)
        return fail(LOCAL_OPEN)
    if d.plex_idle is not None and (not d.plex_idle() or (state == "offloaded" and _local_open(old_stub, d))):
        # a viewer came while it was fetched, or a reader Plex lists no session for (a download, a copy, a
        # player that only just started) opened the old stub: deferred, no try used. Only the background
        # swap asks; a failed row's reader is stuck already and only the swap helps it
        _rollback_prepared(db, rec, d)
        return fail(LOCAL_OPEN)
    rec["phase"] = "linking"
    journal_put(db, rec)
    err = _complete(db, rec, d)
    if err:
        if nid in journal_all(db):
            # the swap is kept for recover_swaps, and its import with it: the record deleted now
            # (the new row holds the path) would leave an import nothing removes after a rollback
            imported.clear()
        return fail(err)
    try:  # the copies that are left go with the file; each is proven against the new one
        key = qualify.content_key(pick["nzb"])
        left = [] if born else [{**e, "proven": None} for e in bk.load(db, row)
                                if e.get("hash") not in (None, key) and (e.get("proven") or {}).get("ok", True)]
        if left and (new := st.get(db, nid)):
            bk.sync(db, new, bk.add(db, new, left))
    except Exception as e:  # noqa: BLE001  # the swap is done; the nightly search finds them again
        log.warning("substitute %s: the other copies were not taken over (%s)", nid[:8], type(e).__name__)
    return ops.Result(True, "failed", 0, ops.RESTORED_NOTE)


# ---- the swap journal: every step of a swap is either undone or finished after a crash
# One kv key per record (`<base>:<id>`): two processes (the runner and a by-hand command) that
# write different records never overwrite each other, which one shared JSON blob could not promise.

JOURNAL_KEY = "substitute_swaps"
UNDO_KEY = "substitute_undo"
PLEX_KEY = "substitute_plex"
ARR_KEY = "substitute_arr"
PLEX_GIVE_UP_S = 24 * 3600.0
ARR_GIVE_UP_S = 24 * 3600.0
ARR_RESCAN_EVERY_S = 3600.0  # the rescan is sent again at most this often while the record is old
HASH_SIZE_NOTE = "the size of the release changed"
HASH_RECHECK_CHUNKS = 256  # the row's state is read again this often (1 GiB) while its hash is built
# Waits before each new read of a chunk whose read raised (AltMount closed the stream early: an
# IncompleteRead). Seen live: one such fault 10 GB in stopped the build, which starts again at 0.
HASH_READ_PAUSES = (2.0, 10.0, 30.0)
# A hash build's progress (offset, chunk digests, SHA-256 midstate) is kept per release, not per
# swap: a rollback leaves it, so the next try reads on from there instead of from byte 0.
HASHCK = "substitute_hashck:"
HASHCK_TTL_S = 7 * 24 * 3600.0
HASH_MOVING_S = 3600.0


class _ReadFault(Exception):
    """A chunk could not be read even after HASH_READ_PAUSES: a fault of the read path, not
    proof that the release is bad."""


class _BadRelease(ops.OpsError):
    """Proof that the release itself is bad: a wrong size, a short read, a zero run. Nothing else
    is: an AltMount that does not answer, the state db or the stub's own bytes say nothing of it."""


def _read_chunk(reader, remote, off, n):
    for i in range(len(HASH_READ_PAUSES) + 1):
        try:
            return reader.read_range(remote, off, n)
        except Exception as e:  # noqa: BLE001
            if i == len(HASH_READ_PAUSES) or STOP.is_set():
                raise _ReadFault(f"read at {off} failed: {str(e) or type(e).__name__}") from e
            log.warning("substitute hash build: read at %d failed (%s); again in %.0fs",
                        off, type(e).__name__, HASH_READ_PAUSES[i])
            time.sleep(HASH_READ_PAUSES[i])
TMP = ".sub-tmp-"  # L's name + TMP + the new id: the link or file in transit during a swap
HOLD = ".held"  # a local original that a swap took out of the library: <stub root>/<id>.held


def _put(db, base, k, v) -> None:
    st.kv_set(db, f"{base}:{k}", v)


def _one(db, base, k):
    v = st.kv_get(db, f"{base}:{k}")
    return v if isinstance(v, dict) else None


def _del(db, base, k) -> None:
    st.kv_del(db, f"{base}:{k}")


def _all(db, base) -> dict:
    return {k: v for k, v in st.kv_list(db, base + ":").items() if isinstance(v, dict)}


def journal_all(db) -> dict:
    return _all(db, JOURNAL_KEY)


def plex_all(db) -> dict:
    return _all(db, PLEX_KEY)


def arr_all(db) -> dict:
    return _all(db, ARR_KEY)


def undo_all(db) -> dict:
    return _all(db, UNDO_KEY)


def journal_put(db, rec) -> None:
    _put(db, JOURNAL_KEY, rec["nid"], rec)


def journal_drop(db, nid) -> None:
    _del(db, JOURNAL_KEY, nid)


def _watch_snapshot(d: Deps, row) -> dict | None:
    """Plex's watch state of the row, taken before anything moves (None: not known)."""
    if d.plex is None or not row.get("rating_key"):
        return None
    try:
        snap = d.plex.snapshot(str(row["rating_key"]))
    except Exception as e:  # noqa: BLE001  # Plex down: the swap does not wait for it
        log.warning("substitute: Plex state not read (%s)", type(e).__name__)
        return None
    return {"rk": str(row["rating_key"]), "state": snap} if snap else None


def _unlink_quiet(p):
    try:
        os.unlink(p)
    except OSError:
        pass


def _rollback_prepared(db, rec, d: Deps) -> None:
    """The new entry never became L's target: remove what was made for it. The old row, its
    stub and L were not touched."""
    nid = rec["nid"]
    for p in (ops.manifest_path(d.manifest_dir, nid), rec.get("stub")):
        if p:
            _unlink_quiet(p)
    with db:
        db.execute("DELETE FROM files WHERE id=? AND lib_path IS NULL", (nid,))
    if rec.get("booked", 0) > rec.get("read", 0):  # only what was not downloaded is free again
        copy_unbook(db, rec["booked"], rec["ts"])
        copy_room(db, rec["read"], float("inf"), rec["ts"], take=True)
    bk.forget(db, nid)
    journal_drop(db, nid)
    _discard_import(db, d, rec.get("remote"))  # recovery has no build to do it; a path a row uses stays


def _owner_move(db, rec) -> None:
    """One transaction: the library path moves from the loser to the winner (it is unique).
    Idempotent. A swap: winner = the new row, loser = the old one; an undo the other way. The
    winner gets the state it had (`winner_state`, `winner_note`): an undo puts back what the
    original was, not a guess."""
    win, lose = rec["winner"], rec["loser"]
    wst, wnote = rec.get("winner_state") or "offloaded", rec.get("winner_note")
    now = time.time()
    with db:
        db.execute("UPDATE files SET state='failed', restore_note=?, lib_path=?, updated_ts=? "
                   "WHERE id=? AND (lib_path IS NOT ? OR state!='failed')",
                   (ops.RESTORED_NOTE, rec["loser_lib"], now, lose, rec["loser_lib"]))
        db.execute("UPDATE files SET state=?, restore_note=?, lib_path=?, "
                   "updated_ts=? WHERE id=? AND (lib_path IS NOT ? OR state!=? "
                   "OR restore_note IS NOT ?)",
                   (wst, wnote, rec["winner_lib"], now, win, rec["winner_lib"], wst, wnote))


def _owner_back(db, rec) -> None:
    """Reverse of `_owner_move` for a swap whose link could not be made."""
    with db:
        db.execute("UPDATE files SET lib_path=NULL, updated_ts=? WHERE id=?",
                   (time.time(), rec["nid"]))
        db.execute("UPDATE files SET state=?, restore_note=?, lib_path=?, updated_ts=? WHERE id=?",
                   (rec["old_state"], rec.get("old_note"), rec["share"], time.time(), rec["old"]))


def _is(path, link, ino) -> bool:
    """`path` is the symlink whose target ends in `link`, or (with `ino`) the plain file with
    that inode number."""
    try:
        if ino is not None:
            s = os.lstat(path)
            return stat.S_ISREG(s.st_mode) and s.st_ino == ino
        return os.path.islink(path) and os.path.basename(os.readlink(path)) == link
    except OSError:
        return False


def _check(path, link, ino):
    """`_is`, but a path that cannot be read says so: True, False, or None when it is not known
    (the folder is not there, an I/O error: a disk that is not mounted yet looks like this)."""
    try:
        s = os.lstat(path)
    except FileNotFoundError:
        return False if os.path.isdir(os.path.dirname(path) or ".") else None
    except OSError:
        return None
    try:
        if ino is not None:
            return stat.S_ISREG(s.st_mode) and s.st_ino == ino
        return stat.S_ISLNK(s.st_mode) and os.path.basename(os.readlink(path)) == link
    except OSError:
        return None


def _link_state(rec):
    """Where L stands: "old" (still the old entry), "new" (the new one), "other" (read, and
    neither) or "unknown" (L could not be read: nothing may be decided from it)."""
    new_link = os.path.basename(rec["target"]) if rec.get("target") else None
    a = _check(rec["new_lib"], new_link, rec.get("new_ino"))
    if a:
        return "new"
    if rec.get("born"):  # no old entry: the name is free (a), or it cannot be read
        return "old" if a is False else "unknown"
    b = _check(rec["lib"], rec["old_name"], rec.get("old_ino"))
    if b:
        return "old"
    return "unknown" if a is None or b is None else "other"


def _tmp_of(rec) -> str:
    return f"{rec['lib'] or rec['new_lib']}{TMP}{rec['nid']}"


def _swap_link(rec) -> None:
    """Make L (`rec["new_lib"]`) the new entry without a moment in which the name is missing or
    wrong: a temporary link or file next to L is exchanged with it in one atomic step
    (RENAME_EXCHANGE, like promote), and what came out must be the old entry, or it is
    exchanged back and the swap fails. Another name (the release's extension differs): the new
    name is made first, and never over something that exists; the old name goes after. The
    old entry of a local swap (a plain file) is moved to its hold, never deleted; the hold of
    an undo goes back to L the same way."""
    lib, new_lib = rec["lib"], rec["new_lib"]
    tmp = _tmp_of(rec)
    to_file = rec.get("new_ino") is not None  # the winner is a plain file (the undo of a local swap)
    from_file = rec.get("old_ino") is not None  # the loser is a plain file (a local swap)
    held = rec.get("held")
    if lib and not ops.exchange_available():
        raise OSError(errno.ENOSYS, "renameat2 is not available; not swapping without it")
    if to_file:  # the original comes out of its hold into the library folder first
        if not os.path.lexists(tmp):
            os.rename(held, tmp)
        if not _is(tmp, None, rec["new_ino"]):
            raise OSError(errno.EBUSY, "the hold does not hold the original file")

    def put_back():
        if to_file:
            os.rename(tmp, held)
        else:
            _unlink_quiet(tmp)

    if new_lib == lib:
        if not to_file:
            _unlink_quiet(tmp)
            os.symlink(rec["target"], tmp)
        try:
            ops._exchange(tmp, lib)
        except OSError:  # EIO, EXDEV: nothing was exchanged, so nothing may stay beside L
            put_back()
            raise
        if not _is(tmp, rec["old_name"], rec.get("old_ino")):
            ops._exchange(tmp, lib)  # not what we meant to replace: put it back
            put_back()
            raise OSError(errno.EBUSY, "L is not the entry this swap replaces; put back")
        if from_file:
            os.rename(tmp, held)
        else:
            os.unlink(tmp)
    else:
        try:
            if to_file:
                os.link(tmp, new_lib)  # fails when the name exists: never over something
                os.unlink(tmp)
            else:
                os.symlink(rec["target"], new_lib)
        except OSError:
            if to_file:
                put_back()
            raise
        if lib and _is(lib, rec["old_name"], rec.get("old_ino")):
            if from_file:
                os.rename(lib, held)
            else:
                os.unlink(lib)
    ops._fsync_dir(os.path.dirname(new_lib) or ".")
    if lib and lib != new_lib:
        ops._fsync_dir(os.path.dirname(lib) or ".")


def _sweep_tmp(rec) -> bool:
    """Clear what a crash left in transit beside L. A symlink there is never data; a plain file
    there that is the local original goes to its hold. False when the original is still out."""
    tmp = _tmp_of(rec)
    try:
        s = os.lstat(tmp)
    except OSError:
        return True
    if stat.S_ISLNK(s.st_mode):
        _unlink_quiet(tmp)
        return True
    if rec.get("old_ino") is not None and s.st_ino == rec["old_ino"] and rec.get("held"):
        if os.path.lexists(rec["held"]):
            return False
        os.rename(tmp, rec["held"])
        return True
    if rec.get("new_ino") is not None and s.st_ino == rec["new_ino"] and stat.S_ISREG(s.st_mode):
        try:  # an undo's own file: a second link of the original already at L is only a name
            n = os.lstat(rec["new_lib"])
            if n.st_ino == s.st_ino and n.st_dev == s.st_dev:
                os.unlink(tmp)
                return True
        except OSError:
            pass
        if rec.get("held") and not os.path.lexists(rec["held"]):  # the original out of its hold: back
            os.rename(tmp, rec["held"])
        return True
    return False


def _arr_track(db, d: Deps, row_id, share, size, kind, was=None) -> None:
    """Keep asking the arr until its file record is this file (`settle_arr`). was: the share path of the file it replaces."""
    if d.arr is None:
        return
    beside = {**((_one(db, ARR_KEY, row_id) or {}).get("beside") or {}), **_keep_beside(d, row_id, was, share)}
    _put(db, ARR_KEY, row_id, {"share": share, "size": int(size), "ts": d.clock(), "kind": kind, **({"beside": beside} if beside else {})})


def _keep_beside(d: Deps, row_id, was, share) -> dict:
    """{path: its second name in the stub folder} of the files beside L that carry its name (subtitles, .nfo), when the swap changes
    the extension. Sonarr and Radarr take that as a deleted file and move what lies beside it to their recycle bin; `_arr_done` puts it back."""
    out = {}
    if not was or was == share:
        return out
    stem = os.path.splitext(os.path.basename(was))[0]
    folder = os.path.dirname(was)
    for p in paths.disk_paths(folder, ops._path_pairs(d.path_map)) or [folder]:
        try:
            root, why = ops._pick_stub_root(os.path.join(p, stem), None)
            for n in [] if why else os.listdir(p):
                path, end = os.path.join(p, n), n[len(stem):]
                if n.startswith(stem) and end[:1] in (".", "-") and n not in (os.path.basename(was), os.path.basename(share)) \
                        and stat.S_ISREG(os.lstat(path).st_mode):
                    keep = os.path.join(root, f"{row_id}.beside{end}")
                    if not os.path.lexists(keep):
                        os.link(path, keep)
                    out[path] = keep
        except OSError as e:  # the swap is made: a subtitle file never undoes it
            log.warning("%s: files beside L not kept (%s)", row_id, type(e).__name__)
    return out


def _arr_done(db, d: Deps, row_id) -> None:
    """The arr's record is settled or given up: what it threw out beside L goes back, and the record ends."""
    rec = _one(db, ARR_KEY, row_id) or {}
    for path, keep in (rec.get("beside") or {}).items():
        try:
            share = os.path.join(os.path.dirname(rec["share"]), os.path.basename(path))  # a mover may have taken it to another disk
            if not os.path.lexists(path) and not paths.disk_paths(share, ops._path_pairs(d.path_map)):
                os.link(keep, path)
            os.unlink(keep)
        except OSError as e:
            log.warning("%s: a file beside L not put back, it is %s (%s)", row_id, keep, type(e).__name__)
    _del(db, ARR_KEY, row_id)


def _complete(db, rec, d: Deps) -> str | None:
    """Finish a swap whose journal says `linking`: the row, then the link, then the rest, each
    step safe to run again. None when done, else why it could not be. A failure before the link
    puts the rows back; one after it (L already is the new entry) is never rolled back: that
    would leave L pointing at a stub that is removed, so the swap is finished or kept."""
    id, nid = rec["old"], rec["nid"]
    born = bool(rec.get("born"))
    rec.setdefault("swapped", time.time())  # a no-hash original is kept this long past the swap
    rec.update(winner=nid, winner_lib=rec["new_share"], loser=id, loser_lib=rec["dead"],
               winner_state="offloaded", winner_note=None)
    state = _link_state(rec)
    if state == "unknown":  # L cannot be read (a disk not mounted yet): decide nothing
        return "L cannot be read; swap and journal kept"
    if state == "other":
        _owner_back(db, rec)
        _rollback_prepared(db, rec, d)
        return "L is not the tierfs symlink of this row any more; nothing was switched"
    _owner_move(db, rec)
    try:
        if state != "new":
            _swap_link(rec)
    except OSError as e:
        after = _link_state(rec)
        if after == "old":  # verified: L is still the old entry
            _owner_back(db, rec)
            _rollback_prepared(db, rec, d)
            return f"cannot point L at the new entry ({type(e).__name__})"
        if after != "new":
            return f"cannot tell where L points ({type(e).__name__}); swap and journal kept"
        log.warning("%s: substitute: the link is made, a later step failed (%s); finishing", id,
                    type(e).__name__)
    if not born and _link_state(rec) == "new" and rec["new_lib"] != rec["lib"] and _is(
            rec["lib"], rec["old_name"], rec.get("old_ino")):
        try:  # a crash between the two steps of a rename
            if rec.get("old_ino") is not None:
                os.rename(rec["lib"], rec["held"])
            else:
                os.unlink(rec["lib"])
        except OSError as e:
            return f"the old name could not be removed ({type(e).__name__}); swap kept"
    try:
        clean = _sweep_tmp(rec)
    except OSError as e:
        return f"the original could not be put in its hold ({type(e).__name__}); swap kept"
    if not clean:
        return "the original is out of the library but its hold is taken; swap kept"
    if not born and rec["new_share"] != rec["share"]:  # another extension: the allowlist entry follows
        try:
            st.note_only_follow(db, rec["share"], rec["new_share"])
        except Exception as e:  # noqa: BLE001
            log.warning("%s: substitute: the allowlist could not follow the row (%s)", id,
                        type(e).__name__)
    forget_import(db, rec["remote"])
    if born:
        if not any(e["kind"] == "born" for e in st.events(db, nid)):
            st.log_event(db, nid, "born", {"name": rec["name"], "size": rec["size"],
                                           "source": rec["source"], "nzb_path": rec["nzb_path"]})
    elif not any(e["kind"] == "restore_done" and e["detail"].get("substitute") == nid
                 for e in st.events(db, id)):
        st.log_event(db, id, "release_dead", {"nzb_path": rec.get("old_nzb"),
                                              "nzb_path2": rec.get("old_nzb2"),
                                              "replaced_by": nid, "source": rec["source"]})
        st.log_event(db, id, "restore_done", {"name": rec["name"], "size": rec["size"],
                                              "substitute": nid})
        st.log_event(db, nid, "substituted", {"replaces": id, "source": rec["source"],
                                              "nzb_path": rec["nzb_path"], "hashed": False,
                                              "local": bool(rec.get("local"))})
    # the way back: the original's stub and manifest (or its hold) stay until the new file is proven
    if not born:  # a born file has no original to go back to
        _put(db, UNDO_KEY, nid, {k: rec.get(k) for k in (
            "old", "lib", "new_lib", "share", "new_share", "old_name", "ext", "target", "dead",
            "old_state", "old_note", "local", "held", "old_ino", "release", "osize", "nohash",
            "swapped")})
    if rec.get("watch"):
        _put(db, PLEX_KEY, nid, {"path": rec["new_share"], "ts": d.clock(), **rec["watch"]})
    _arr_track(db, d, nid, rec["new_share"], rec["size"], (st.get(db, nid) or {}).get("kind"), rec["share"])
    journal_drop(db, nid)
    log.info("%s: substitute %s is the row's file (%s); hashing in the background", id, nid,
             rec["source"])
    _notify(db, d, nid, rec["new_share"])
    if rec.get("nohash") or (born and not born_hash()):
        return None  # the middle is not read now; the runner hashes it only with TIERING_BORN_HASH=1
    if (st.get(db, nid) or {}).get("sha256"):  # proven before the link (a local original)
        with db:
            db.execute("UPDATE files SET updated_ts=? WHERE id=?", (time.time(), id))
        return None
    dbfile = _db_file(db)

    def hashing():
        # the build runs on another thread, and an sqlite3 connection belongs to the thread
        # that made it: it gets its own
        own = st.open_db(dbfile) if dbfile else db
        try:
            hash_build(own, nid, d)
        finally:
            if own is not db:
                own.close()
    (d.spawn or _thread)(hashing)
    return None


def _notify(db, d: Deps, row_id, share) -> None:
    if not d.notify:
        return
    try:
        d.notify(st.get(db, row_id), share)
    except Exception as e:  # noqa: BLE001  # best effort, like a restore's: settle_arr asks again
        log.warning("%s: substitute notify failed: %s", row_id, type(e).__name__)


def recover_swaps(db, d: Deps) -> dict:
    """After a crash (or at every runner start): finish or undo each swap the journal still
    holds. A swap that had not reached the link is rolled back (L, the old row and its stub were
    never touched); one that had is rolled forward. Returns {"back": n, "forward": n, "stuck": n}."""
    out = {"back": 0, "forward": 0, "stuck": 0, "ids": []}  # ids: the stuck swaps, for a person to undo
    for nid, rec in list(journal_all(db).items()):
        try:
            owner = rec["old"] or nid  # a born swap has no old row
            with ops._id_lock(db, owner) as mine:
                if not mine:  # a hash build that saved its checkpoint lately holds the lock and is working
                    if not _hash_moving(db, nid):
                        out["stuck"] += 1
                        out["ids"].append(nid)
                    continue
                if rec.get("op") == "undo":
                    with ops._id_lock(db, nid) as mine2:  # the substitute is a row of its own too
                        err = _undo_complete(db, rec, d) if mine2 else ops._BUSY
                    out["forward" if err is None else "stuck"] += 1
                    if err is not None:
                        out["ids"].append(nid)
                elif rec.get("phase") != "linking":
                    _rollback_prepared(db, rec, d)
                    st.log_event(db, owner, "substitute_failed",
                                 {"reason": "a crash stopped the swap before the link; rolled back"})
                    out["back"] += 1
                elif st.get(db, nid) is None or not os.path.exists(rec["stub"]):
                    state = _link_state(rec)
                    if state == "old":
                        # verified: L is still the old entry, so the new row and stub can go
                        _owner_back(db, {**rec, "winner": nid})
                        _rollback_prepared(db, rec, d)
                        out["back"] += 1
                    else:
                        # L is the new entry (it would dangle), or it cannot be read (a disk not
                        # mounted yet), or it is something else: decide nothing, keep the journal
                        if rec.get("noted") != state:  # once per state, not once per runner pass
                            st.log_event(db, owner, "substitute_failed",
                                         {"reason": f"L is {state} and the new row or stub is missing;"
                                                    " journal kept"})
                            journal_put(db, {**rec, "noted": state})
                        out["stuck"] += 1
                        out["ids"].append(nid)
                else:
                    err = _complete(db, rec, d)
                    if err and _link_state(rec) in ("new", "unknown"):
                        out["stuck"] += 1
                        out["ids"].append(nid)
                    elif err:
                        st.log_event(db, owner, "substitute_failed", {"reason": err})
                        out["back"] += 1
                    else:
                        out["forward"] += 1
        except Exception as e:  # noqa: BLE001  # looked at again at the next pass
            log.error("%s: swap recovery failed: %s", rec.get("old") or nid, type(e).__name__)
            out["stuck"] += 1
            out["ids"].append(nid)
    return out


# ---- undo: put the original back

def undo_substitute(db, nid, d: Deps, apply=True) -> ops.Result:
    """Put the original entry back as L's target:
    `python -m offload.runner --undo-substitute <new id>` (TIERING_APPLY=1; without it a dry
    run). The new id is in the `substituted` event. Only while the original's stub and manifest
    (or, for a local file, its hold) are still there: they are kept until the substitute is
    proven, then for the orphan grace days. The row gets back the state it had. The substitute
    is retired like any replaced row."""
    u = _one(db, UNDO_KEY, nid)
    new = st.get(db, nid)
    if not u or new is None:
        return ops.Result(False, new and new["state"], 0, "no swap is recorded for this id")
    old_id = u["old"]
    with ops._id_lock(db, old_id) as mine, ops._id_lock(db, nid) as mine2:  # both rows: the substitute may be a whole row
        if not (mine and mine2):
            return ops.Result(False, new["state"], 0, ops._BUSY)
        old = st.get(db, old_id)
        local = bool(u.get("local"))
        if local:
            if old is None or not u.get("held") or not _is(u["held"], None, u.get("old_ino")):
                return ops.Result(False, new["state"], 0, "the original's hold is gone")
        elif old is None or not old.get("stub_path") or not os.path.exists(old["stub_path"]) \
                or not os.path.exists(ops.manifest_path(d.manifest_dir, old_id)):
            return ops.Result(False, new["state"], 0, "the original's stub or manifest is gone")
        promoted = new["state"] == "whole"  # a play promoted it: L is a plain local file now
        if new["state"] not in ("offloaded", "whole") or new.get("lib_path") != u["new_share"]:
            return ops.Result(False, new["state"], 0, "the substitute no longer owns the library path")
        if promoted and not local:  # the promoted file would need a hold of its own
            return ops.Result(False, new["state"], 0,
                              "the substitute was promoted and the original is offloaded: no hold for its file")
        if promoted and _one(db, UNDO_KEY, old_id) is not None:  # its record would be written over
            return ops.Result(False, new["state"], 0,
                              "the original is itself a swap's substitute still kept for its undo; not now")
        old_ino = None
        if promoted:  # the plain file at L is the loser: its inode is what `_link_state` looks for
            try:
                s = os.lstat(u["new_lib"])
            except OSError:
                return ops.Result(False, new["state"], 0, "L cannot be read; not touching it")
            if not stat.S_ISREG(s.st_mode):
                return ops.Result(False, new["state"], 0, "L is not the promoted file; not touching it")
            old_ino = s.st_ino
        otarget = None if local else (os.path.join(d.tierfs_mount, os.path.basename(old["stub_path"]))
                                      if d.tierfs_mount else old["stub_path"])
        rec = {"op": "undo", "phase": "linking", "old": old_id, "nid": nid, "lib": u["new_lib"],
               "new_lib": u["lib"], "share": u["new_share"], "new_share": u["share"],
               "old_name": None if promoted or not new.get("stub_path") else os.path.basename(new["stub_path"]),
               "old_ino": old_ino, "promoted": promoted, "target": otarget,
               "local": local, "held": u.get("held"), "new_ino": u.get("old_ino") if local else None,
               "winner": old_id, "winner_lib": u["share"], "loser": nid,
               "winner_state": u.get("old_state") or "offloaded", "winner_note": u.get("old_note"),
               "old_state": u.get("old_state"), "old_note": u.get("old_note"),
               "loser_lib": os.path.join(os.path.dirname(u["new_share"]),
                                         f"{DEAD_PREFIX}{nid}-{os.path.basename(u['new_share'])}")}
        if _link_state(rec) == "other":
            return ops.Result(False, new["state"], 0, "L is not the substitute's link; not touching it")
        if not apply:
            return ops.Result(True, new["state"], 0, "dry run: would restore the original",
                              dry_run=True)
        journal_put(db, rec)
        err = _undo_complete(db, rec, d)
        if err:
            return ops.Result(False, new["state"], 0, err)
    return ops.Result(True, rec["winner_state"], 0, "the original is back")


def _undo_complete(db, rec, d: Deps) -> str | None:
    nid, old_id = rec["nid"], rec["old"]
    state = _link_state(rec)
    if state == "unknown":
        return "L cannot be read; journal kept, asked again"
    # another extension: the restored name may be a new Plex item; the substitute item's state is taken before the row moves
    watch = _watch_snapshot(d, st.get(db, nid) or {}) if rec["new_share"] != rec["share"] else None
    if state == "other":
        try:
            if not _sweep_tmp(rec):  # the original came out of its hold: it goes back first
                return "the original is out of its hold and the hold is taken; journal kept"
        except OSError as e:
            return f"the original could not be put in its hold ({type(e).__name__}); journal kept"
        journal_drop(db, nid)
        return "L is not the substitute's link; not touching it"
    _owner_move(db, rec)
    try:
        if _link_state(rec) != "new":
            _swap_link(rec)
    except OSError as e:
        if _link_state(rec) != "new":
            return f"cannot point L back at the original ({type(e).__name__})"  # journal stays: retried
        log.warning("%s: undo: the link is made, a later step failed (%s); finishing", old_id,
                    type(e).__name__)
    if _link_state(rec) == "new" and rec["new_lib"] != rec["lib"]:
        if rec.get("old_ino") is not None:  # a crash between the two steps of a rename: the promoted file
            if _is(rec["lib"], None, rec["old_ino"]) and not os.path.lexists(rec["held"]):
                try:
                    os.rename(rec["lib"], rec["held"])  # to its hold, never deleted
                except OSError as e:
                    return f"the promoted file could not be put in its hold ({type(e).__name__}); journal kept"
        elif _is(rec["lib"], rec["old_name"], None):
            _unlink_quiet(rec["lib"])  # the old name of a rename, a symlink here
    _sweep_tmp(rec)
    # the release is not picked again for the original (offloaded or promoted substitute alike)
    _mark_bad(db, old_id, (st.get(db, nid) or {}).get("nzb_path"))
    if rec.get("promoted") and _is(rec["held"], None, rec["old_ino"]):
        # the promoted file now sits in the hold: keep it for the grace days (`prune_holds`), and
        # a second undo with the original's id swaps it back
        _put(db, UNDO_KEY, old_id, {
            "old": nid, "lib": rec["lib"], "new_lib": rec["new_lib"], "share": rec["share"],
            "new_share": rec["new_share"], "old_name": None, "ext": None, "target": None, "dead": None,
            "old_state": "whole", "old_note": None, "local": True, "held": rec["held"],
            "old_ino": rec["old_ino"], "release": None, "osize": (st.get(db, nid) or {}).get("size"),
            "nohash": True, "swapped": time.time()})
    if rec["new_share"] != rec["share"]:
        try:
            st.note_only_follow(db, rec["share"], rec["new_share"])
        except Exception:  # noqa: BLE001
            pass
    st.log_event(db, old_id, "substitute_undone", {"substitute": nid})
    st.log_event(db, nid, "substitute_undone", {"restored": old_id})
    # a file with a rebuilt stretch goes back on the follow-up the swap ended (exact repair, plex-sps.list)
    ev = next((e["detail"] for e in reversed(st.events(db, old_id)) if e["kind"] == "stitched"), None)
    if ev and (st.get(db, old_id) or {}).get("sha256") != ev.get("was"):
        st.kv_update(db, "stitched_pending",
                     lambda cur: {**(cur or {}), str(old_id): {"was": ev.get("was"), "since": time.time()}}, {})
    _del(db, UNDO_KEY, nid)
    _del(db, PLEX_KEY, nid)
    if watch:  # settle_plex looks the restored name up and puts the state on the row that is back
        _put(db, PLEX_KEY, old_id, {"path": rec["new_share"], "ts": d.clock(), **watch})
    _arr_done(db, d, nid)
    old = st.get(db, old_id) or {}
    _arr_track(db, d, old_id, rec["new_share"], old.get("size") or 0, old.get("kind"), rec["share"])
    journal_drop(db, nid)
    _notify(db, d, old_id, rec["new_share"])
    return None


def _unproven(db, nid, u, new) -> bool:
    """The substitute is not proven: no sha256 yet, or for a no-hash swap (an upgrade) the grace
    days since the swap are not over; or the arr has not taken the new file."""
    from . import swapproof
    if _one(db, ARR_KEY, nid) is not None or not swapproof.proven(db, nid, u, new, time.time()):
        return True  # the new file's own proof (spots decoded, articles there, 7 days) comes first, whatever the swap was
    if u.get("nohash"):
        g = hold_grace_days()
        return g <= 0 or time.time() - float(u.get("swapped") or 0) < g * 86400
    return not new.get("sha256")


def original_held(db, id) -> bool:
    """True while the original `id` of a swap must be kept: its substitute is not proven yet
    (a hash build that has not ended gives it no sha256), the arr has not taken the new file
    yet, or the swap is not finished."""
    try:
        for nid, u in undo_all(db).items():
            if u.get("old") != id:
                continue
            new = st.get(db, nid)
            if new is not None and new["state"] == "offloaded" and _unproven(db, nid, u, new):
                return True
        return any(r.get("old") == id for r in journal_all(db).values())
    except Exception:  # noqa: BLE001  # cannot tell: keep it
        return True


def _line_held(db, id) -> bool:
    """`original_held` for `id` or for any row that took its place since. The undo record of a
    replaced row is pruned, so the line is followed by the `restore_done` a swap writes on the
    row it replaces."""
    seen = set()
    try:
        while id and id not in seen:
            if original_held(db, id):
                return True
            seen.add(id)
            id = next((e["detail"]["substitute"] for e in reversed(st.events(db, id))
                       if e["kind"] == "restore_done" and e["detail"].get("substitute")), None)
    except Exception:  # noqa: BLE001  # cannot tell: keep it
        return True
    return False


def swap_original(db, id) -> bool:
    """True while the row `id` is, or may be, a swap's original: an undo record or the journal names it. Unlike
    `original_held` this outlives the proof: the hold and the undo stay, so a proven swap is still undoable."""
    try:
        return any(u.get("old") == id for u in undo_all(db).values()) \
            or any(r.get("old") == id for r in journal_all(db).values())
    except Exception:  # noqa: BLE001  # cannot tell: keep it
        return True


def prune_undo(db) -> int:
    """Drop the undo records that can never be used again: the substitute is no longer the
    row's file (retired, promoted, gone), or the original's stub or hold is gone. A local
    original's record stays while its hold exists, whatever became of the substitute: the hold
    is a full-size file that only `prune_holds` may remove. Returns how many were dropped."""
    n = 0
    for nid, u in undo_all(db).items():
        if u.get("local"):
            gone = not (u.get("held") and os.path.lexists(u["held"]))
        else:
            new = st.get(db, nid)
            old = st.get(db, u.get("old")) if u.get("old") else None
            gone = new is None or new["state"] != "offloaded" or old is None \
                or not (old.get("stub_path") and os.path.exists(old["stub_path"]))
        if gone:
            _del(db, UNDO_KEY, nid)
            n += 1
    return n


def hold_grace_days() -> float:
    """How long a local original stays in its hold after the substitute was proven: the
    orphan grace days (TIERING_ORPHAN_GRACE_DAYS, default 7; 0 keeps holds for good)."""
    try:
        v = os.environ.get("TIERING_ORPHAN_GRACE_DAYS")
        return 7.0 if v in (None, "") else max(0.0, float(v))
    except ValueError:
        return 7.0


def prune_holds(db, d: Deps) -> int:
    """Remove the hold of a local original once the substitute is proven (its sha256 is
    recorded; a no-hash upgrade: the grace days since the swap), the arr has taken the new file, and the grace days passed since the proof (the
    original row's `updated_ts`, which the proof moves). Only the very file that was moved there
    (its inode) is removed, and the undo record goes with it: after this, undo is not possible.
    A hold whose substitute is not proven or is gone stays. Returns how many were removed."""
    from . import swapproof
    grace = hold_grace_days()
    if grace <= 0:
        return 0
    n = 0
    for nid, u in undo_all(db).items():
        held = u.get("held")
        if not (u.get("local") and held):
            continue
        new, old = st.get(db, nid), st.get(db, u.get("old"))
        # a substitute that is gone, or no longer the library's file (deleted, failed, replaced
        # by an upgrade), has no proof to wait for: the hold goes after the same grace days
        orphan = new is None or (new["state"] not in ("offloaded", "promoting", "whole")
                                 and new.get("lib_path") != u.get("new_share"))
        if orphan and _line_held(db, nid):
            continue  # another release took its place and is not proven yet: this hold may be the only whole copy
        if not swapproof.proven(db, nid, u, new, time.time()) or not swapproof.hold_free(db, nid, u):
            continue  # a new file that plays (spots decoded, every article there), 7 days after its swap; a hold a torrent has waits for its label
        if not orphan and (new is None or old is None
                           or new["state"] not in ("offloaded", "promoting", "whole")
                           or _unproven(db, nid, u, new)):
            continue
        try:
            # the move into the hold; a no-hash swap has no proof to restart it
            since = u["swapped"] if u.get("nohash") else (old or {}).get("updated_ts") or os.lstat(held).st_ctime
        except OSError:
            continue
        if time.time() - float(since) < grace * 86400:
            continue
        if not _is(held, None, u.get("old_ino")):
            continue  # not the file that was moved there: never touched
        try:
            os.unlink(held)
        except OSError as e:
            log.warning("%s: hold not removed (%s)", u.get("old"), type(e).__name__)
            continue
        st.log_event(db, u["old"], "substitute_hold_removed", {"substitute": nid,
                                                               "bytes": u.get("osize")})
        _del(db, UNDO_KEY, nid)
        n += 1
    return n


def _plex_matches(saved: dict, cur: dict | None) -> bool:
    """The item shows what the watch state taken before the swap had: watched when it was (the
    API can only mark an item watched, once, not set a play count), and the resume point."""
    if not cur:
        return False
    if int(saved.get("viewCount") or 0) > 0 and int(cur.get("viewCount") or 0) < 1:
        return False
    return not saved.get("viewOffset") or abs(
        int(cur.get("viewOffset") or 0) - int(saved["viewOffset"])) <= PLEX_OFFSET_TOL_MS


PLEX_OFFSET_TOL_MS = 5000


def settle_plex(db, d: Deps) -> int:
    """Watch state. Plex keeps an item by its path, so a swap under the same name keeps the
    ratingKey and with it the watched flag and the resume point of every user: that is checked
    by reading the item back, not assumed. A pick that would change the file name is refused
    before the swap (`_name_change`), so a new key can only come from Plex itself; then the state
    taken before the swap is put on the new item with the server's token, which carries the
    owner's state only (stated in the event), and read back before the record is settled. Plex
    scans in its own time, so this is asked at every runner pass until the item shows or
    PLEX_GIVE_UP_S pass. One library listing serves every record of the pass. Returns how many
    records were settled."""
    if d.plex is None:
        return 0
    p = plex_all(db)
    if not p:
        return 0
    lister = getattr(d.plex, "rating_keys", None)
    try:
        keys = lister([r["path"] for r in p.values()]) if lister else None
    except Exception:  # noqa: BLE001  # Plex down: later
        return 0
    done = 0
    for nid, rec in p.items():
        try:
            rk = keys.get(rec["path"]) if keys is not None else d.plex.rating_key_of(rec["path"])
        except Exception:  # noqa: BLE001
            rk = None
        if rk is None:
            if d.clock() - float(rec.get("ts") or 0) > PLEX_GIVE_UP_S:
                st.log_event(db, nid, "substitute_plex_unsettled",
                             {"was": rec.get("rk"), "why": "the item did not show in Plex"})
                _del(db, PLEX_KEY, nid)
                done += 1
            continue
        saved = rec.get("state") or {}
        try:
            cur = d.plex.snapshot(str(rk))
        except Exception:  # noqa: BLE001
            continue
        moved = str(rk) != str(rec["rk"])
        if not moved:
            # the same item: Plex kept it, and with it every user's state. Nothing is written:
            # the snapshot is older than the swap, and a viewer may have moved on since
            st.log_event(db, nid, "substitute_plex_kept", {"rating_key": str(rk),
                                                           "read_back": True})
            _del(db, PLEX_KEY, nid)
            done += 1
            continue
        if rec.get("applied") and _plex_matches(saved, cur):
            with db:
                db.execute("UPDATE files SET rating_key=? WHERE id=?", (str(rk), nid))
            st.log_event(db, nid, "substitute_plex_migrated",
                         {"from": rec["rk"], "to": str(rk), "scope": "server owner only",
                          "read_back": True})
            _del(db, PLEX_KEY, nid)
            done += 1
            continue
        if d.clock() - float(rec.get("ts") or 0) > PLEX_GIVE_UP_S:
            st.log_event(db, nid, "substitute_plex_unsettled",
                         {"was": rec.get("rk"), "now": str(rk),
                          "why": "the watch state did not read back as it was"})
            _del(db, PLEX_KEY, nid)
            done += 1
            continue
        if rec.get("applied"):
            continue  # put on once; read back again at the next pass, never written twice
        if int((cur or {}).get("viewCount") or 0) or int((cur or {}).get("viewOffset") or 0):
            # the new item has state of its own (someone watched it): never overwrite it
            st.log_event(db, nid, "substitute_plex_unsettled",
                         {"was": rec.get("rk"), "now": str(rk),
                          "why": "the new item already has watch state of its own; not overwritten"})
            _del(db, PLEX_KEY, nid)
            done += 1
            continue
        try:  # a new key with no state: put the old state on, and read it back next pass
            d.plex.apply(str(rk), saved)
        except Exception as e:  # noqa: BLE001
            log.warning("%s: Plex watch state not carried over (%s)", nid, type(e).__name__)
            continue
        _put(db, PLEX_KEY, nid, {**rec, "applied": True})
    return done


def settle_arr(db, d: Deps) -> int:
    """The arr must end up with a file record that is the new file (its path and size), or the
    next scan of the arr could forget the file. Each pass asks the arr (`d.arr.check`) and
    sends the rescan again (hourly) while it does not match; the original is kept meanwhile
    (`original_held`). Gives up after ARR_GIVE_UP_S with `substitute_arr_unsettled`.
    Also prunes the undo records that cannot be used any more. Returns how many records ended."""
    prune_undo(db)
    prune_holds(db, d)
    done = 0
    if d.arr is None:
        return 0
    for rid, rec in arr_all(db).items():
        row = st.get(db, rid)
        if row is None:
            _arr_done(db, d, rid)
            continue
        try:
            res = d.arr.check(row, rec["share"], int(rec["size"]))
        except Exception as e:  # noqa: BLE001  # arr down: later
            log.warning("%s: arr not asked (%s)", rid, type(e).__name__)
            continue
        if res == "synced":
            st.log_event(db, rid, "substitute_arr_synced", {})
            _arr_done(db, d, rid)
            done += 1
        elif res == "no_arr":
            # no arr is configured or none owns this path: nothing will ever sync it, and
            # nothing is held for it. One event, no rescans
            st.log_event(db, rid, "substitute_arr_none", {"why": "no arr item owns this path"})
            _arr_done(db, d, rid)
            done += 1
        elif d.clock() - float(rec.get("ts") or 0) > ARR_GIVE_UP_S:
            st.log_event(db, rid, "substitute_arr_unsettled", {"answer": str(res)})
            _arr_done(db, d, rid)
            done += 1
        elif d.clock() - float(rec.get("rescan") or rec.get("ts") or 0) >= ARR_RESCAN_EVERY_S:
            _notify(db, d, rid, rec["share"])  # the rescan again, hourly
            _put(db, ARR_KEY, rid, {**rec, "rescan": d.clock()})
    return done


def _db_file(db) -> str:
    r = db.execute("PRAGMA database_list").fetchone()
    return (r["file"] if r else "") or ""


def no_spawn(fn):
    """`Deps.spawn` for a process that ends soon (a by-hand switch): the hash build is not
    started here. The manifest stays `pending` and the runner builds it (`_resume_hashes`)."""


def _thread(fn):
    threading.Thread(target=fn, daemon=True, name="substitute-hash").start()


_hashing: set = set()
_hashing_mu = threading.Lock()
# Set when the process is asked to stop (the runner's SIGTERM): every hash build, whichever thread
# runs it, ends at its next chunk and leaves its manifest pending for the next start. Without it
# a build reading a whole file through the mount held the runner's shutdown until it was killed.
STOP = threading.Event()


def hash_build(db, nid, d: Deps, *, stop: threading.Event | None = None,
               out: dict | None = None) -> bool | None:
    """Read the whole middle once, record each chunk's BLAKE3 and refuse any chunk with a zero
    run; the same pass makes the whole file's SHA-256 (the stub's head and tail are read from
    disk and must still be what was written). On success the row gets its `sha256`, the chunk
    list and the final manifest are written and it returns True: the row can be promoted like
    any other. On a zero run or a read fault the manifest stays pending (tierfs keeps checking
    for zero runs), the row keeps no `sha256` and an event `substitute_hash_failed` says why.
    One build per id at a time: None when this process or another one (a by-hand switch beside
    the runner) is already building it, or when the row is not `offloaded` now (retired by a
    later substitute, or failed by hand): nothing is read, and the caller may ask again later.
    False means the build ran and stopped (a zero run, a read fault, a stop request)."""
    with _hashing_mu:
        if nid in _hashing:
            return None  # already being built in this process: not a stopped build
        _hashing.add(nid)
    try:
        with ops._id_lock(db, f"{nid}.hash") as mine:
            if not mine:
                return None
            return _hash_build(db, nid, d, stop, {} if out is None else out)
    finally:
        with _hashing_mu:
            _hashing.discard(nid)


def _stub_part(stub, off, n, want_b3, sha, what):
    """Feed [off, off+n) of the stub to `sha`. It must still be what the build wrote."""
    b3 = blake3.blake3()
    with open(stub, "rb") as f:
        f.seek(off)
        left = n
        while left:
            b = f.read(min(ops.CHUNK, left))
            if not b:
                raise ops.OpsError(f"the stub's {what} is short")
            b3.update(b)
            sha.update(b)
            left -= len(b)
    if b3.hexdigest() != want_b3:
        raise ops.OpsError(f"the stub's {what} is not what was written")


def _hashck_key(row) -> str:
    return HASHCK + hashlib.sha256(
        f"{row['remote_path']}\0{int(row['size'])}\0{row['head_b3']}\0{row['tail_b3']}".encode()).hexdigest()[:40]


def _hash_moving(db, nid) -> bool:
    """The swap's hash build saved a checkpoint within the last hour: a long whole-file read, not a stuck swap."""
    try:
        ck = st.kv_get(db, _hashck_key(st.get(db, nid)))
        return isinstance(ck, dict) and time.time() - float(ck.get("ts") or 0) < HASH_MOVING_S
    except Exception:  # noqa: BLE001  # no row or no checkpoint: not known to be moving
        return False


def _hash_build(db, nid, d, stop, out):
    # out["kind"]: why it did not finish: cap (read budget spent), stop (the runner stops), proof
    # (the release itself is bad: a zero run, a short read, a wrong size), fault (everything else,
    # such as a read that kept failing: tried again later, the release is not marked bad). The event
    # says it as `cause`: the runner alerts with _once(kind, id, **detail), which a key `kind` would break
    row = st.get(db, nid)
    if row is None:
        return False
    if row["state"] != "offloaded":
        return None  # a retired row is never read again: its whole file would be fetched for nothing
    remote, size = row["remote_path"], int(row["size"])
    # the cheap check first: a release whose size changed is never read, and takes no token of
    # the cap on whole-file background reads
    try:
        if int(d.reader.size(remote)) != size:
            raise _BadRelease(HASH_SIZE_NOTE)
    except Exception as e:  # noqa: BLE001
        log.error("%s: substitute hash build not started: %s", nid, e)
        out["kind"] = "proof" if isinstance(e, _BadRelease) else "fault"  # a size call that failed is no proof
        st.log_event(db, nid, "substitute_hash_failed",
                     {"reason": str(e)[:200], "offset": 0, "cause": out["kind"]})
        return False
    if d.reads is not None and not d.reads.take():
        out["kind"] = "cap"
        return None  # the rolling cap on background whole-file reads: asked again later
    head, tail, cs = int(row["head_len"]), int(row["tail_len"]), ops.CHUNK_SIZE
    mid_end = size - tail
    sums, off = [], head
    sha = sha256resume.new()
    ck_key = _hashck_key(row)
    ck = st.kv_get(db, ck_key)
    try:
        blob = bytes.fromhex(ck["sums"]) if isinstance(ck, dict) else b""
        sha2 = sha256resume.new(bytes.fromhex(ck["sha"])) if blob else None
        if (sha2 is not None and (ck["remote"], ck["size"], ck["head_b3"], ck["tail_b3"])
                == (remote, size, row["head_b3"], row["tail_b3"]) and ck["off"] == head + len(blob) // 32 * cs
                and len(blob) % 32 == 0 and head < ck["off"] <= mid_end):
            sums, off, sha = [blob[i:i + 32] for i in range(0, len(blob), 32)], ck["off"], sha2
            log.info("%s: substitute hash build resumes at %d", nid, off)
    except (KeyError, TypeError, ValueError):
        pass  # an unreadable checkpoint is no checkpoint

    def save():
        if sha.state() is None or not sums:
            return
        try:  # a checkpoint that cannot be written never fails the build itself
            now = time.time()
            for k, v in st.kv_list(db, HASHCK).items():
                if now - float((v or {}).get("ts") or 0) > HASHCK_TTL_S:
                    st.kv_del(db, HASHCK + k)
            st.kv_set(db, ck_key, {"remote": remote, "size": size, "head_b3": row["head_b3"],
                                   "tail_b3": row["tail_b3"], "off": off, "ts": now,
                                   "sums": b"".join(sums).hex(), "sha": sha.state().hex()})
        except Exception as e:  # noqa: BLE001
            log.warning("%s: substitute hash checkpoint not saved: %s", nid, type(e).__name__)
    try:
        if off == head:  # a resumed build already has the head in its SHA state
            _stub_part(row["stub_path"], 0, head, row["head_b3"], sha, "head")
        checked = len(sums)
        while off < mid_end:
            if STOP.is_set() or (stop is not None and stop.is_set()):
                save()
                out["kind"] = "stop"
                return False
            if len(sums) - checked >= HASH_RECHECK_CHUNKS:
                checked = len(sums)
                save()
                if d.plex_idle is not None and not d.plex_idle():
                    out["kind"] = "busy"
                    return None  # a viewer came: the swap waits, no try is used
                cur = st.get(db, nid)
                if cur is None or cur["state"] != "offloaded":
                    log.warning("%s: substitute hash build stopped: the row was retired", nid)
                    return None  # the rest of a retired row's file is never fetched
            n = min(cs, mid_end - off)
            pacing.ask(n)  # nobody watches a hash build: it shares the 100 Mbit/s of the downloads nobody waits for
            raw = _read_chunk(d.reader, remote, off, n)
            if len(raw) != n:
                raise _BadRelease(f"short read at {off}")
            if has_zero_run(raw):
                raise _BadRelease(f"missing segments at {off}")
            sums.append(blake3.blake3(raw).digest())
            sha.update(raw)
            off += n
        _stub_part(row["stub_path"], mid_end, tail, row["tail_b3"], sha, "tail")
    except Exception as e:  # noqa: BLE001
        log.error("%s: substitute hash build stopped: %s", nid, e)
        out["kind"] = "proof" if isinstance(e, _BadRelease) else "fault"
        if out["kind"] == "proof":
            st.kv_del(db, ck_key)  # the release itself is bad: its progress is worth nothing
        elif off < mid_end:  # past the middle the SHA state holds part of the tail: the last checkpoint stays
            save()
        st.log_event(db, nid, "substitute_hash_failed",
                     {"reason": str(e)[:200], "offset": off, "cause": out["kind"]})
        return False
    blob = b"".join(sums)
    # the row's sha256 first, the manifest last: a stop in between leaves the manifest pending,
    # so the build runs again; a row never has a final manifest without its sha256
    with db:
        cur = db.execute("UPDATE files SET sha256=?, updated_ts=? WHERE id=? AND state='offloaded'",
                         (sha.hexdigest(), time.time(), nid))
    if cur.rowcount != 1:
        st.log_event(db, nid, "substitute_hash_failed", {"reason": "the row is gone or retired"})
        return False
    ops.write_chunks(d.manifest_dir, nid, blob)
    try:
        with open(ops.manifest_path(d.manifest_dir, nid)) as f:
            man = json.load(f)
    except (OSError, ValueError):
        st.log_event(db, nid, "substitute_hash_failed", {"reason": "manifest unreadable"})
        return False
    man.pop("pending", None)
    man["chunks_b3"] = blake3.blake3(blob).hexdigest()
    ops.write_manifest(d.manifest_dir, man)
    st.log_event(db, nid, "substitute_hashed", {"chunks": len(sums), "sha256": True})
    # proven: the original's grace days start now, not at the swap
    u = _one(db, UNDO_KEY, nid)
    if u:
        with db:
            db.execute("UPDATE files SET updated_ts=? WHERE id=?", (time.time(), u["old"]))
    st.kv_del(db, ck_key)
    log.info("%s: substitute hash build done (%d chunks)", nid, len(sums))
    return True


def substitute_release(db, row, d: Deps, apply=True) -> ops.Result:
    """The one switch target: pick the release, import it, make it the row's file. This is the
    `restore` callable `switch_live` and `auto_switch` take (signature `(db, row, apply, keep_name)`
    via `make_restore`). A failure changes nothing and its reason says why the player was left."""
    if apply and d.plex_idle is not None:
        # only the background replace (it passes plex_idle) waits out a deferral: a live switch
        # for a viewer at a dead stretch is never held back by one
        wait = _deferred(db, row["id"], d)
        if wait:
            return ops.Result(False, row["state"], int(row.get("step") or 0), wait)
    if apply and (row.get("state") == "whole" and d.reads is not None and not d.reads.available()
                  or not _swap_room(db, d, _swap_size(db, row, d))):
        # the whole file would be read: with a cap spent nothing is imported or fetched first
        _defer_until(db, row["id"], READS_SPENT, d, _swap_size(db, row, d))
        return ops.Result(False, row["state"], int(row.get("step") or 0), READS_SPENT)
    if apply and row.get("state") == "whole" and row.get("lib_path") and d.open_holders is not None:
        # a local file someone is reading is never swapped (build checks again before and after
        # the fetch). Asked first, so a retry while a viewer holds it costs no indexer search,
        # grab or import: the runner asks again every minute for as long as the file stays open
        lib, why = ops._resolve_lib(row["lib_path"], d.path_map)
        if not why and _local_open(lib, d):
            return ops.Result(False, row["state"], int(row.get("step") or 0), LOCAL_OPEN)
    pick = choose(db, row, d, apply)
    said = {"why": pick.get("why") or {}, "rejected": (pick.get("rejected") or [])[:MAX_NAMED]}
    if not pick["ok"]:
        st.log_event(db, row["id"], "substitute_failed", {"reason": pick["reason"], **said})
        if apply and OVER_DAY in said["why"] and row.get("state") != "whole" and not (pick.get("unchecked") or pick.get("unsure")):
            # only copies no day has room for are left: it waits as one of them, with its alert (Redownloader._no_room)
            _defer_until(db, row["id"], READS_SPENT, d, d.swap_day_bytes + 1)
            return ops.Result(False, row["state"], int(row.get("step") or 0), READS_SPENT)
        return ops.Result(False, row["state"], int(row.get("step") or 0), pick["reason"])
    st.log_event(db, row["id"], "substitute_pick", {
        "source": pick["source"], "title": pick.get("name") or pick["title"], "resolution": pick.get("resolution"),
        **(pick.get("facts") or {}), **said})
    if not apply:
        return ops.Result(True, row["state"], 0, f"dry run: would switch to the {pick['source']} "
                          "release (nothing was imported, so its cut is not proved)", dry_run=True)
    return build(db, row, pick, d)


def make_restore(d: Deps):
    """`restore(db, row, apply, keep_name=True)` for `switch_live`, backed by the substitute."""
    def restore(db, row, apply, keep_name=True):
        return substitute_release(db, row, d, apply)
    return restore
