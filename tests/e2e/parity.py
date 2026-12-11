"""Parity scenarios: an offloaded title must behave in Plex exactly like a local one.

Loaded by plex_e2e.py (see `_load_extras` there); `register(host, scen)` adds the scenarios to its table
and hands over its helpers (`host.say`, `host.Plex`, ...). Everything above the "live scenarios" line is
pure logic with no Plex, disk or clock, and is unit-tested in CI (test_parity.py).

The A/B helper: the same check runs on the offloaded try row and on a local control title of the same
container and video codec, and both results are printed side by side with a verdict:
  parity         both pass (and, where a comparison applies, they agree)
  offload-worse  the offloaded row fails (or is worse) where the control passes
  both-fail      both fail, so the check proves nothing either way
  control-worse  the control fails and the offloaded row passes: the control is broken, no proof
Only `parity` is a PASS. A check marked optional (a feature the server may not offer) that fails on both
sides is an INFO line, and so is a check one side could not compare ("not compared").

Scenarios (all read their targets from the environment or pick.json, never from this file). Every one but
arr-orphans also runs on an episode as `<name>-episode`, with the episode try row, control and test row:
  parity-watched     part play, stop: view offset, continue watching, On Deck, mark watched / unwatched
  parity-audio       audio track switch on a multi-audio title: the player, the server and the playing session
                     take the new track and the play goes on (SKIP with a reason when one track)
  parity-subtitle    an external subtitle: one already beside the title is selected, fetched and played with
                     (nothing written); else an .srt added after the offload is picked up, played with, removed
  parity-seek        target vs reported position at 5 points, within a tolerance, against the control
  parity-directplay  direct play across the end of the local head: starts, stays direct play from the library
                     file, plays 120 s of film, longest stall
  parity-transcode   a server transcode at E2E_TRANSCODE_KBPS that starts past the local head: segments, re-encode,
                     bitrate
  parity-resume      a resume point stored past the local head: the play starts there and goes on
  parity-two-streams the player plays while a second client reads another range of the same file: the player is
                     sampled every 3 s and must not stall, the reader gets every byte, equal to the local file
  parity-first-frame seconds to the first moving frame for a cold start in the remote middle and for a start in
                     the head, each within E2E_FIRST_FRAME_S (the measured value is printed)
  parity-ondeck      progress at 30 %: view offset, On Deck, Continue Watching, the section's On Deck; on an
                     episode, the next episode comes on deck once this one is watched
  parity-scan-intact a scan of the item's folder changes nothing about the item, makes no duplicate, fetches nothing
  parity-thumbs-markers  read-only: credits and intro markers, preview thumbnails and the poster are there where
                     the server prefs say they should be
  parity-download-original   the original-file download: the try row is downloaded whole and its hash compared
                     with the row's recorded SHA-256 (a whole row with none is sampled past its head, in the
                     middle and at the end for zero-filled blocks); a local title by its first 256 MiB
  parity-download-transcoded the phone sync download: queued, transcoded by the server, delivered, in the asked-for
                     format, decodes end to end (offload side only unless E2E_TDL_CONTROL=1)
  parity-replace-during-play the file is renamed by the arr, moved, or upgraded while a play is in the local
                     head; then the play seeks past the head and must go on without a restart, and Plex, the
                     arr and the row must follow the new name (OFF unless E2E_ARR_LIFECYCLE=1; disposable row).
                     The rename and the move are undone at the end (RESTORE FAILED and a non-zero exit if not)
  arr-rename, arr-upgrade, arr-delete   arr lifecycle on a disposable test row (OFF unless E2E_ARR_LIFECYCLE=1);
                     arr-delete only runs on an item with one Media and one Part
  Safety, for the owner's real server and files: a scenario that changes watched state is a SKIP on a title that is
  already watched or in progress (its history cannot be put back exactly) and, for an episode, on a show or
  library that deletes episodes after playing. Every title it runs on has its watched state snapshotted first and
  restored and read back after (a FAIL when it cannot be put back exactly). An undo that changes what the account
  holder sees (watched state, progress, the stream chosen) is sent only on proof that the harness made that very
  change: the state is the one the harness noted in its record right after its own call, or is where its own
  player is, or the server's history gives the completed view to a harness device. The time of a change is never
  proof. Without proof, or when a source of it cannot be read, nothing is sent, the record stays, and the line is
  a FAIL that starts "needs owner" (a non-zero exit); a read-only scenario only reports a change. Nothing scans,
  rescans, moves a link back or removes
  a written subtitle while tierfs is not healthy (a SKIP, or left for the next run). A kill (SIGTERM, SIGHUP) runs
  every cleanup step; each change with an undo is also recorded in E2E_PENDING_UNDO_FILE before it is made (only
  under the run lock plex_e2e holds: one run at a time), its record is cleared only once the undo is read back,
  and the next run replays what is left before it does anything else. `pending-undo` lists the records,
  `discard-undo <key>...|all` drops them unreplayed. The head-crossing play scenarios (directplay, transcode,
  resume, two-streams, first-frame) are a SKIP on a whole try row.
  arr-orphans        read-only: the orphan cleanup respected its grace on every "L replaced" row

Environment (besides the harness's own):
  E2E_CONTROL_RK        rating key of a local (whole, never offloaded) control title of the same container and
                        video codec; or a "control" entry in pick.json ({"id": <row id>}) whose row is whole
  E2E_CONTROL_EPISODE_RK  the same for the episode variants (or a "control_episode" entry in pick.json)
  E2E_EPISODE_TRY_ROLE  pick.json role of the offloaded episode try row (default try_episode)
  E2E_SEEK_POINTS       fractions of the duration to seek to, in order (default 0.5,0.9,0.1,0.7,0.3)
  E2E_SEEK_TOL_MS       allowed distance between target and reported position (default 5000)
  E2E_PARITY_CAP_S      longest run of one scenario, 120 to 900 (default 900); the offload side gets 55 % of it
  E2E_TRANSCODE_KBPS    video bitrate the transcode and the transcoded download ask for (default 2000)
  E2E_FIRST_FRAME_S     the first-frame limit in seconds (default 15)
  E2E_TDL_BUDGET_S      parity-download-transcoded's own cap, 300 to 7200 (default 1800): the server transcodes
                        the whole title before the phone may fetch it, longer than 900 s for a feature film
  E2E_TDL_CONTROL=1     run the transcoded download on the control as well (twice the time)
  E2E_TDL_DIR           folder for the transcoded download (default the temp folder; the file is removed after)
  E2E_ARR_LIFECYCLE=1   needed by arr-rename, arr-upgrade, arr-delete and parity-replace-during-play
  E2E_ARR_ROLE          pick.json role of the disposable test row (default arrtest); the entry must say
                        "disposable": true next to its "id"
  E2E_ARR_EPISODE_ROLE  the same for the episode variants (default arrtest_episode)
  E2E_ARR_UPGRADE_WAIT_S  how long an upgrade waits for the arr to replace the file (default 3600)
  E2E_REPLACE_MODE      parity-replace-during-play: auto (rename when the arr lists one, else move), rename, move
                        or upgrade (default auto)
  E2E_ALLOW_SERIES_RESCAN=1  let parity-replace-during-play's rename and move run on an episode: their undo needs
                        an arr rescan, which Sonarr can only do for the whole series (SKIP without it)
  E2E_PENDING_UNDO_FILE where the pending undos are recorded (default /state/sync-test/e2e-pending-undo.json)
  E2E_REPLACE_BUDGET_S  parity-replace-during-play's budget from the start of the play (default 840); an upgrade's
                        wait for the arr's download comes on top (E2E_ARR_UPGRADE_WAIT_S)
"""
import functools
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET

H = None  # the host module (plex_e2e), set by register()

PARITY, OFFLOAD_WORSE, BOTH_FAIL, CONTROL_WORSE = "parity", "offload-worse", "both-fail", "control-worse"
NOT_COMPARED = "not compared"
DEFAULT_POINTS = (0.5, 0.9, 0.1, 0.7, 0.3)
DAY = 86400
MARKER = "E2E PARITY SUBTITLE CUE"
ORPHAN_NOTE = "L replaced"
GONE_NOTE = "L gone: removed by the arr or the user"
KINDS = ("movie", "episode")
PLEX_TYPE = {"movie": 1, "episode": 4}
REPLACE_MODES = ("auto", "rename", "move", "upgrade")
BIF_MAGIC = b"\x89BIF\r\n\x1a\n"
IMAGE_SUBS = {"pgs", "hdmv_pgs_subtitle", "dvd_subtitle", "vobsub", "dvdsub", "dvb_subtitle"}
SCAN_KEYS = ("found", "medias", "parts", "sizes", "missing", "duration", "guid", "views")


# ---- pure logic -------------------------------------------------------------------------------

class Outcome:
    """One check on one title: whether it held, a short value for the report, a note (counts only), and
    `n`, the number a comparator weighs when it is not the value itself (seconds, say)."""

    def __init__(self, ok, value=None, note="", n=None):
        self.ok, self.value, self.note, self.n = bool(ok), value, note, n

    def __repr__(self):
        return f"Outcome({self.ok!r}, {self.value!r}, {self.note!r})"


def _weighed(o):
    return o.n if o.n is not None else o.value


def verdict(off, ctl, worse=None):
    """The A/B verdict of two Outcomes. `worse(off, ctl)` (their `n`, else their value) may call a pair of
    passing results unequal (the offloaded one is the worse); it is never asked when either failed."""
    if off.ok and ctl.ok:
        return OFFLOAD_WORSE if worse is not None and worse(_weighed(off), _weighed(ctl)) else PARITY
    if off.ok:
        return CONTROL_WORSE
    return OFFLOAD_WORSE if ctl.ok else BOTH_FAIL


def worse_by(margin):
    """A comparator: the offloaded number is worse when it is larger than the control's by more than `margin`.
    Anything that is not a number on both sides is never worse."""
    def worse(a, b):
        return isinstance(a, (int, float)) and isinstance(b, (int, float)) and a > b + margin
    return worse


def _fmt(o):
    v = "" if o.value is None else f" {o.value}"
    n = f" ({o.note})" if o.note else ""
    return ("ok" if o.ok else "FAIL") + v + n


def side_by_side(name, off, ctl, v):
    return f"{name}: offload [{_fmt(off)}] | control [{_fmt(ctl)}] -> {v}"


def compare_all(off, ctl, worse=None):
    """{name: (Outcome off, Outcome ctl, verdict)} for every check name either side ran. A name only
    one side has counts as a failure of the side that lacks it."""
    out = {}
    for name in list(off) + [n for n in ctl if n not in off]:
        a = off.get(name) or Outcome(False, note="not run")
        b = ctl.get(name) or Outcome(False, note="not run")
        out[name] = (a, b, verdict(a, b, (worse or {}).get(name)))
    return out


def line_kind(name, a, b, v, optional=()):
    """PASS, FAIL or INFO for one A/B line: INFO when a side passed without comparing anything, or when an
    optional check failed on both sides (the server does not offer that feature here)."""
    if a.ok and b.ok and NOT_COMPARED in (a.value, b.value):
        return "INFO"
    if v == BOTH_FAIL and name in optional:
        return "INFO"
    return "PASS" if v == PARITY else "FAIL"


def parse_points(text, default=DEFAULT_POINTS):
    """Fractions of the duration, in the order given. Anything unusable gives the default."""
    try:
        pts = tuple(float(x) for x in str(text).split(",") if x.strip())
    except (TypeError, ValueError):
        return default
    if not 1 <= len(pts) <= 12 or any(not 0.02 <= p <= 0.98 for p in pts):
        return default
    return pts


def _int(v, d):
    try:
        return int(v)
    except (TypeError, ValueError):
        return d


def _clamp(v, d, lo, hi):
    return min(max(_int(v, d), lo), hi)


def parse_config(env, pick=None, kind="movie"):
    """The scenarios' settings from the environment (a mapping) and pick.json (a dict or None), for a movie
    or an episode (`kind`): the episode variants read their own pick.json roles and control."""
    pick = pick if isinstance(pick, dict) else {}
    kind = kind if kind in KINDS else "movie"
    ep = kind == "episode"

    def entry(role):
        e = pick.get(role)
        return e if isinstance(e, dict) else {}

    try_role = (env.get("E2E_EPISODE_TRY_ROLE") or "try_episode") if ep else "try"
    ctl = entry("control_episode" if ep else "control")
    role = (env.get("E2E_ARR_EPISODE_ROLE") or "arrtest_episode") if ep else (env.get("E2E_ARR_ROLE") or "arrtest")
    arr = entry(role)
    mode = str(env.get("E2E_REPLACE_MODE") or "auto").strip().lower()
    return {
        "kind": kind,
        "try_role": try_role,
        "try_id": str(entry(try_role).get("id") or ""),
        "control_rk": str(env.get("E2E_CONTROL_EPISODE_RK" if ep else "E2E_CONTROL_RK") or "").strip(),
        "control_id": str(ctl.get("id") or ""),
        "points": parse_points(env.get("E2E_SEEK_POINTS", "")),
        "tol_ms": min(max(_int(env.get("E2E_SEEK_TOL_MS"), 5000), 500), 60_000),
        "arr_enabled": env.get("E2E_ARR_LIFECYCLE") == "1",
        "arr_role": role,
        "arr_id": str(arr.get("id") or ""),
        "arr_disposable": arr.get("disposable") is True,
        "upgrade_wait_s": min(max(_int(env.get("E2E_ARR_UPGRADE_WAIT_S"), 3600), 60), 86400),
        "cap_s": _clamp(env.get("E2E_PARITY_CAP_S"), 900, 120, 900),
        "transcode_kbps": _clamp(env.get("E2E_TRANSCODE_KBPS"), 2000, 200, 20_000),
        "first_frame_s": _clamp(env.get("E2E_FIRST_FRAME_S"), 15, 1, 300),
        "tdl_budget_s": _clamp(env.get("E2E_TDL_BUDGET_S"), 1800, 300, 7200),
        "tdl_control": env.get("E2E_TDL_CONTROL") == "1",
        "tdl_dir": str(env.get("E2E_TDL_DIR") or "").strip(),
        "replace_mode": mode if mode in REPLACE_MODES else "auto",
        "replace_budget_s": _clamp(env.get("E2E_REPLACE_BUDGET_S"), 840, 120, 900),
    }


def within_tolerance(target_ms, reported_ms, play_ms, tol_ms):
    """(ok, error ms). After a seek to `target_ms` the play may have run for up to `play_ms` before the
    position was read, so the right answer is anywhere in [target, target + play_ms]; the error is the
    distance outside that interval (0 inside it), and it must not exceed `tol_ms`."""
    lo, hi = target_ms, target_ms + max(play_ms, 0)
    err = lo - reported_ms if reported_ms < lo else reported_ms - hi if reported_ms > hi else 0
    return err <= tol_ms, err


def media_family(md):
    """(container, video codec) of the first media of a Plex metadata dict, lower case."""
    m = ((md or {}).get("Media") or [{}])[0]
    return (str(m.get("container") or "").lower(), str(m.get("videoCodec") or "").lower())


def same_family(a, b):
    fa, fb = media_family(a), media_family(b)
    return bool(fa[0] and fa[1]) and fa == fb


def ids_in_container(mc):
    """Every rating key listed in a Plex MediaContainer, whether flat (onDeck) or in hubs."""
    out = set()
    for m in (mc or {}).get("Metadata") or []:
        out.add(str(m.get("ratingKey")))
    for hub in (mc or {}).get("Hub") or []:
        for m in hub.get("Metadata") or []:
            out.add(str(m.get("ratingKey")))
    return out


def make_srt(duration_ms, step_ms=10_000, cap=2000):
    """A subtitle file with one short cue every `step_ms` over the duration (at most `cap` cues)."""
    def ts(ms):
        h, r = divmod(int(ms), 3_600_000)
        m, r = divmod(r, 60_000)
        s, ms3 = divmod(r, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms3:03d}"
    n = max(1, min(cap, int(duration_ms) // max(step_ms, 1)))
    return "".join(f"{i + 1}\n{ts(i * step_ms)} --> {ts(i * step_ms + 2000)}\n{MARKER} {i + 1}\n\n" for i in range(n))


def sidecar_path(media_path, lang="en"):
    """Where Plex looks for an external subtitle of `media_path`: beside it, same stem."""
    return os.path.splitext(media_path)[0] + f".{lang}.srt"


def orphan_expectation(state, note, updated_ts, now, grace_days):
    """What the orphan cleanup owes a row: "n/a" (not an orphan candidate), "keep" (inside its grace:
    stub and manifest must still be there) or "due" (grace passed: it may remove them, and may still
    keep them for its own reasons). A grace of 0 turns the cleanup off."""
    if state != "failed" or note != ORPHAN_NOTE:
        return "n/a"
    if grace_days <= 0 or not updated_ts:
        return "keep"
    return "due" if now - float(updated_ts) >= grace_days * DAY else "keep"


def delete_is_safe(snap):
    """A Plex delete may run only on a row whose library path is our link and which has no real local file."""
    return snap.get("state") == "offloaded" and snap.get("link") == "ours" and snap.get("real_local") == 0


def state_diff(snap, now):
    """Names of the watched-state facts that differ between a snapshot and a later read: viewCount (which is
    the watched flag), viewOffset and lastViewedAt. ["unreadable"] when either side is missing."""
    if not snap or not now:
        return ["unreadable"]
    names = {"count": "viewCount (watched flag)", "offset": "viewOffset", "last": "lastViewedAt"}
    return [n for k, n in names.items() if snap.get(k) != now.get(k)]


def one_media_only(md, lib_path, kind="movie"):
    """(ok, why): a Plex delete of the item removes every Media and Part under it, so it is only safe when the
    item has exactly one Media with one Part, that part is the row's file, and (episode) the file is not a
    multi-episode one."""
    media = (md or {}).get("Media") or []
    parts = [x for m in media for x in m.get("Part") or []]
    if len(media) != 1 or len(parts) != 1:
        return False, f"the item has {len(media)} media and {len(parts)} part(s): a delete would remove all of them"
    base = os.path.basename(lib_path or "")
    if not base or os.path.basename(parts[0].get("file") or "") != base:
        return False, "the item's one part is not the test row's file"
    if kind == "episode":
        i, e = _int(md.get("index"), None), _int(md.get("indexEnd"), None)
        if i is not None and e is not None and e != i:
            return False, "the file holds several episodes: a delete would remove the others"
    return True, ""


def sample_offsets(size, head_len, length):
    """Starts of the byte ranges a download is sampled at when no whole-file hash is known: just past the local
    head, the middle and the end of the file (each `length` bytes, inside the file, without repeats)."""
    if size <= 0 or length <= 0:
        return []
    length = min(length, size)
    out = []
    for at in (head_len, size // 2, size - length):
        at = max(0, min(int(at), size - length))
        if at not in out:
            out.append(at)
    return out


def judge_bytes(got_sha, src_sha, complete, zero=0):
    """Outcome of the 'bytes equal the source' check of a download: against the whole-file hash when it is known,
    else only a check that nothing sampled is zero-filled."""
    if not complete:
        return Outcome(False, "incomplete")
    if zero:
        return Outcome(False, "zero-filled", f"{zero} MiB block(s) of zeros")
    if src_sha:
        return Outcome(got_sha == src_sha, "equal" if got_sha == src_sha else "differ", "the whole file's SHA-256")
    return Outcome(True, NOT_COMPARED, "no source hash and no local file to compare")


def judge_lifecycle(phase, before, after, now=None, grace_days=7.0):
    """Problems (a list of short strings) in the state after an arr rename, upgrade or Plex delete.
    A snapshot is {state, note, stub, manifest, link ours|missing|replaced, real_local (count of real
    files at the library path), updated_ts}. Empty list means consistent."""
    bad = []
    if after.get("real_local", 0) < before.get("real_local", 0):
        bad.append("a real local file was removed")
    if phase == "upgrade":
        if after.get("state") != "failed" or after.get("note") != ORPHAN_NOTE:
            bad.append(f"row is {after.get('state')} / {after.get('note')}, not failed / {ORPHAN_NOTE}")
        if after.get("real_local") != 1 or after.get("link") != "replaced":
            bad.append("the new file at the library path is not a single real file")
    elif phase == "rename":
        if after.get("state") != before.get("state"):
            bad.append(f"row state changed {before.get('state')} -> {after.get('state')}")
        if after.get("real_local") != before.get("real_local"):
            bad.append("the number of real local files changed")
    elif phase == "delete":
        if after.get("state") not in ("offloaded", "failed"):
            bad.append(f"row is {after.get('state')} after the delete")
        if after.get("state") == "failed" and after.get("note") not in (GONE_NOTE, None, ""):
            bad.append(f"row failed with an unexpected note ({after.get('note')})")
        if after.get("real_local", 0) != 0:
            bad.append("a real local file appeared at the library path")
    due = orphan_expectation(after.get("state"), after.get("note"), after.get("updated_ts"),
                             now if now is not None else time.time(), grace_days) == "due"
    if not due:
        if not after.get("stub"):
            bad.append("the stub is gone")
        if not after.get("manifest"):
            bad.append("the manifest is gone")
    return bad


def stream_decision(md):
    """How the server sends a session's media, from its /status/sessions entry: directplay, directstream,
    transcode or unknown."""
    ts = (md or {}).get("TranscodeSession")
    if isinstance(ts, list):
        ts = ts[0] if ts else None
    if isinstance(ts, dict) and ts:
        return "transcode" if str(ts.get("videoDecision") or "").lower() == "transcode" else "directstream"
    decs = [str(p.get("decision") or "").lower() for m in (md or {}).get("Media") or [] for p in m.get("Part") or []]
    if not decs:
        return "unknown"
    if "transcode" in decs:
        return "transcode"
    if any(d in ("copy", "directstream") for d in decs):
        return "directstream"
    return "directplay" if all(d in ("", "directplay") for d in decs) else "unknown"


def session_stream_id(md, stream_type):
    """The id of the stream of this type (2 audio, 3 subtitle) a session plays: the one marked selected,
    else the only one listed; "" when the session lists none."""
    st = [s for m in (md or {}).get("Media") or [] for p in m.get("Part") or [] for s in p.get("Stream") or []
          if _int(s.get("streamType"), 0) == stream_type]
    sel = [s for s in st if s.get("selected")] or (st if len(st) == 1 else [])
    return str(sel[0].get("id")) if sel else ""


def advance_stats(samples):
    """Facts of a play sampled as [(wall time s, position ms or None when no session)]: film seconds
    played (forward movement only), wall seconds, samples with no session, the largest jump back (s), and
    the longest stall (s): the longest wall time with no forward movement, from the first sample to the
    first advance, between advances, and from the last advance to the last sample."""
    if not samples:
        return {"film_s": 0.0, "wall_s": 0.0, "missing": 0, "back_s": 0.0, "stall_s": 0.0}
    t_first, t_last = samples[0][0], samples[-1][0]
    film = back = 0
    stall, last_adv, prev = 0.0, t_first, None
    for t, v in samples:
        if v is None:
            continue
        if prev is not None and v > prev:
            film += v - prev
            stall = max(stall, t - last_adv)
            last_adv = t
        elif prev is not None and v < prev:
            back = max(back, prev - v)
        prev = v
    stall = max(stall, t_last - last_adv)
    return {"film_s": film / 1000, "wall_s": t_last - t_first, "missing": sum(1 for _, v in samples if v is None),
            "back_s": back / 1000, "stall_s": stall}


def judge_advance(st, ratio=0.5, max_missing=1, max_back_s=10, max_stall_s=30):
    """(ok, reasons) for advance_stats: at least `ratio` s of film per wall second, the session listed in all
    but `max_missing` samples, no jump back over `max_back_s`, no stall over `max_stall_s`."""
    why = []
    if st["film_s"] < ratio * st["wall_s"]:
        why.append(f"{st['film_s']:.0f} s of film in {st['wall_s']:.0f} s")
    if st["missing"] > max_missing:
        why.append(f"no session in {st['missing']} samples")
    if st["back_s"] > max_back_s:
        why.append(f"jumped back {st['back_s']:.0f} s")
    if st["stall_s"] > max_stall_s:
        why.append(f"stalled {st['stall_s']:.0f} s")
    return not why, why


def parse_hls(body):
    """[(duration s or None, uri)] of an HLS playlist in order, each duration from the #EXTINF before its uri."""
    text = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body or "")
    out, dur = [], None
    for ln in text.splitlines():
        ln = ln.strip()
        if ln.startswith("#EXTINF:"):
            try:
                dur = float(ln[8:].split(",")[0])
            except ValueError:
                dur = None
        elif ln and not ln.startswith("#"):
            out.append((dur, ln))
            dur = None
    return out


def hls_start_index(body, segs):
    """Index in `segs` (parse_hls of `body`) of the segment holding the playlist's #EXT-X-START TIME-OFFSET, or 0
    without one. Plex lists a transcode's whole title from 0 and numbers its segments by position in the title,
    so one started at an offset fills only the segments from there: it answers every one before it at once with
    a lone TS packet ("blank segment ... we got started with an offset", job 0890 in Plex's log)."""
    text = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body or "")
    m = re.search(r"#EXT-X-START:.*?TIME-OFFSET=([0-9.]+)", text)
    if not m:
        return 0
    want, at = float(m.group(1)), 0.0
    for i, (dur, _) in enumerate(segs):
        if dur is None:
            return 0
        if at + dur > want:
            return i
        at += dur
    return 0


def seg_kbps(nbytes, dur_s):
    """Kilobits per second of `nbytes` over `dur_s` seconds of media, or None without a duration."""
    if not dur_s or dur_s <= 0:
        return None
    return nbytes * 8 / 1000 / dur_s


# A transcoded segment no bigger than this holds no picture: Plex does not hold a request for a segment it has not
# encoded yet, it answers at once with a lone TS packet (188 B) or an empty body (jobs 0881, 0885: segment 0 was
# 188 B when asked right after the playlist and 253 KB minutes later). A real 8 s segment is tens of KB.
HLS_EMPTY_SEG = 2 * 188
# A segment that stays empty this long is given up and the next one asked (at most HLS_SPARE_SEGS past n_segs),
# so one segment Plex never fills (e.g. the encoder starting one segment later) cannot use the whole budget.
HLS_SEG_WAIT_S = 120
HLS_SPARE_SEGS = 2
# Below this the transcode measured no real video (0881: three 188 B answers passed as "ok 0 kbps").
TRANSCODE_MIN_KBPS = 64


def _video_timeline(body):
    """The video timeline (a dict) in a player's timeline poll answer, JSON or XML, or None when there is none."""
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", "replace")
    body = (body or "").strip()
    tls = []
    try:
        if body.startswith("{"):
            tls = (json.loads(body).get("MediaContainer") or {}).get("Timeline") or []
        elif body.startswith("<"):
            tls = [dict(e.attrib) for e in ET.fromstring(body).iter("Timeline")]
    except (ValueError, AttributeError, ET.ParseError):
        tls = []
    if isinstance(tls, dict):
        tls = [tls]
    for t in tls:
        if isinstance(t, dict) and str(t.get("type") or "") == "video":
            return t
    return None


def parse_timeline(body):
    """(state, time ms or None) of the video timeline in a player's timeline poll answer, JSON or XML;
    ("", None) when there is none."""
    t = _video_timeline(body)
    if t is None:
        return "", None
    v = t.get("time")
    return str(t.get("state") or ""), (_int(v, None) if v not in (None, "") else None)


def timeline_item(body):
    """(state, rating key) of the video timeline in a player's timeline poll answer: the title the player itself
    says it holds. ("", "") when there is none."""
    t = _video_timeline(body) or {}
    rk = str(t.get("ratingKey") or "") or str(t.get("key") or "").rstrip("/").rpartition("/")[2]
    return str(t.get("state") or ""), rk


def _pref_on(v):
    return str(v if v is not None else "").strip().lower() not in ("", "never", "0", "false")


def expected_features(kind, prefs):
    """What Plex should have made for an item of this kind under these server prefs: {credits, intro, bif}.
    Intro markers are made for episodes only."""
    prefs = prefs or {}
    return {"credits": _pref_on(prefs.get("GenerateCreditsMarkerBehavior")),
            "intro": kind == "episode" and _pref_on(prefs.get("GenerateIntroMarkerBehavior")),
            "bif": _pref_on(prefs.get("GenerateBIFBehavior"))}


def bif_first_jpeg(body):
    """(image count, the first image is a JPEG) of a Plex preview-thumbnail (BIF) file; (0, False) if not one."""
    b = bytes(body or b"")
    if len(b) < 72 or b[:8] != BIF_MAGIC:
        return 0, False
    count = struct.unpack_from("<I", b, 12)[0]
    first = struct.unpack_from("<I", b, 68)[0]
    return count, count > 0 and b[first:first + 3] == b"\xff\xd8\xff"


def scan_diff(before, after, keys=SCAN_KEYS):
    """What a scan changed about an item, as short strings with no names: [] when nothing did."""
    out = []
    for k in keys:
        a, b = (before or {}).get(k), (after or {}).get(k)
        if a != b:
            out.append(f"{k} changed" if k == "guid" else f"{k} {a} -> {b}")
    return out


def looks_like_subtitle(body, codec=""):
    """Is this body a subtitle a player can render: text cues for a text format, a real payload for an image one?"""
    b = bytes(body or b"")
    if str(codec or "").lower() in IMAGE_SUBS:
        return len(b) >= 512
    t = b[:65536].decode("utf-8", "replace").upper()
    return any(m in t for m in ("-->", "DIALOGUE:", "WEBVTT", "<SYNC"))


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_probe(doc):
    """{duration_s, height, video_kbps, vcodec, audio (stream count)} of an ffprobe -show_format -show_streams
    JSON document. The video bitrate is the stream's own, else the container's less every audio stream's."""
    doc = doc if isinstance(doc, dict) else {}
    streams = [s for s in doc.get("streams") or [] if isinstance(s, dict)]
    fmt = doc.get("format") if isinstance(doc.get("format"), dict) else {}
    v = next((s for s in streams if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), {})
    aud = [s for s in streams if s.get("codec_type") == "audio"]
    vb = _num(v.get("bit_rate"))
    if vb is None:
        tot = _num(fmt.get("bit_rate"))
        ab = [_num(a.get("bit_rate")) for a in aud]
        if tot is not None:
            vb = tot - sum(ab) if ab and all(x is not None for x in ab) else tot
    return {"duration_s": _num(fmt.get("duration")) or _num(v.get("duration")), "height": _int(v.get("height"), 0),
            "video_kbps": vb / 1000 if vb is not None else None, "vcodec": str(v.get("codec_name") or ""),
            "audio": len(aud)}


def judge_transcoded(probe, src_ms, want_h, kbps):
    """(ok, reasons) for a transcoded download: the whole duration (within 2 %, at least 5 s), a picture no
    taller than asked, a video bitrate no more than half again the one asked, video and audio present."""
    why = []
    want = src_ms / 1000
    d = probe.get("duration_s")
    if d is None or abs(d - want) > max(5.0, 0.02 * want):
        why.append(f"duration {'unknown' if d is None else int(d)} s, source {int(want)} s")
    h = probe.get("height") or 0
    if not 0 < h <= want_h:
        why.append(f"height {h}, asked at most {want_h}")
    vk = probe.get("video_kbps")
    if vk is None or vk > 1.5 * kbps:
        why.append(f"video {'unknown' if vk is None else int(vk)} kbps, asked {kbps}")
    if not probe.get("vcodec"):
        why.append("no video stream")
    if (probe.get("audio") or 0) < 1:
        why.append("no audio stream")
    return not why, why


def range_total(status, content_range, content_length):
    """The whole file's size as a download answer states it: from Content-Range on a 206, Content-Length on a
    200; None when it does not say."""
    if status == 206:
        tail = str(content_range or "").rpartition("/")[2].strip()
        return _int(tail, None) if tail and tail != "*" else None
    if status == 200:
        return _int(content_length, None)
    return None


def replace_checks(mode, before, after, new_base, row_after, new_size=None):
    """{check name: (ok, text)} for an item whose file was renamed, moved or upgraded during a play. The texts
    hold counts and booleans only, never names. `before` is {part_base, part_size, views, markers, guid};
    `after` {found, items, views, markers, guid, bases: [(base name, size, available)]}; `row_after` the
    state DB row now (or None); `new_size` the new file's size when it is not the old one (an upgrade)."""
    out = {"same item": (bool(after.get("found")), "Plex still lists the item under the same key"),
           "one item": (after.get("items") == 1, f"{after.get('items')} library item(s) for it"),
           "watched kept": (after.get("views") == before.get("views"),
                            f"view count {before.get('views')} -> {after.get('views')}")}
    if mode != "upgrade":
        out["markers kept"] = (after.get("markers") == before.get("markers"),
                               f"markers {before.get('markers')} -> {after.get('markers')}")
    g0, g1 = before.get("guid") or "", after.get("guid") or ""
    out["match kept"] = (bool(g0) and g0 == g1, "match " + ("unchanged" if g0 and g0 == g1 else "changed or missing"))
    size = new_size or before.get("part_size")
    avail = [(b, s) for b, s, ok in after.get("bases") or [] if ok]
    has_new = bool(new_base) and any(b == new_base and (not size or s == size) for b, s in avail)
    out["plex has the new file"] = (has_new, f"{len(avail)} available part(s); one under the new name with the "
                                    f"expected size: {has_new}")
    if new_base and new_base != before.get("part_base"):
        left = sum(1 for b, _ in avail if b == before.get("part_base"))
        out["old name gone"] = (left == 0, f"{left} available part(s) left under the old name")
    row = row_after or {}
    if mode in ("rename", "move"):
        named = os.path.basename(row.get("lib_path") or "") == new_base
        out["row follows"] = (row.get("state") not in (None, "failed") and named,
                              f"row {row.get('state')}, its library path has the new name: {named}")
    elif mode == "upgrade":
        out["row retired"] = (row.get("state") == "failed" and row.get("restore_note") == ORPHAN_NOTE,
                              f"row {row.get('state')}")
    return out


def arr_commands(kind, ids, series_id, file_ids):
    """The arr command bodies {rename, rescan, search} for a movie (Radarr) or episodes of a series (Sonarr)."""
    if kind == "episode":
        return {"rename": {"name": "RenameFiles", "seriesId": series_id, "files": list(file_ids)},
                "rescan": {"name": "RescanSeries", "seriesId": series_id},
                "search": {"name": "EpisodeSearch", "episodeIds": list(ids)}}
    mid = list(ids)[0] if ids else None
    return {"rename": {"name": "RenameFiles", "movieId": mid, "files": list(file_ids)},
            "rescan": {"name": "RescanMovie", "movieId": mid},
            "search": {"name": "MoviesSearch", "movieIds": list(ids)}}


def pending_rename_ids(kind, props, file_id):
    """The file ids of the arr's rename proposals that are our file (a series lists every episode's)."""
    if file_id is None:
        return []
    key = "episodeFileId" if kind == "episode" else "movieFileId"
    return sorted({p.get(key) for p in props or [] if isinstance(p, dict) and p.get(key) == file_id})


def moved_name(path):
    """Where the move test puts the library link: the same folder, a new name, the same extension."""
    stem, ext = os.path.splitext(path)
    return stem + ".e2e" + ext


def same_item_count(kind, md, listing):
    """How many items of `listing` are the item `md`: the same season and episode number for an episode
    (listing = the show's leaves), the same match for a movie."""
    md = md or {}
    if kind == "episode":
        s, e = _int(md.get("parentIndex"), None), _int(md.get("index"), None)
        if s is None or e is None:
            return 0
        return sum(1 for x in listing or [] if _int(x.get("parentIndex"), None) == s and _int(x.get("index"), None) == e)
    g = md.get("guid") or ""
    return sum(1 for x in listing or [] if g and x.get("guid") == g)


def next_leaf(leaves, rk):
    """The episode after `rk` in a show's leaves (in order), or None."""
    keys = [str((x or {}).get("ratingKey")) for x in leaves or []]
    if str(rk) not in keys:
        return None
    i = keys.index(str(rk))
    return leaves[i + 1] if i + 1 < len(leaves) else None


# ---- live scenarios ---------------------------------------------------------------------------

class Title:
    def __init__(self, label, rk, row=None, lib=""):
        self.label, self.rk, self.row, self.lib = label, str(rk), row, lib


def _name(base, kind):
    return base + ("-episode" if kind == "episode" else "")


def _cfg(kind="movie"):
    return parse_config(os.environ, _pick(), kind)


def _pick():
    try:
        return json.load(open("/state/sync-test/pick.json"))
    except (OSError, ValueError):
        return {}


def _meta(plex, rk, **params):
    return H._meta(plex, rk, **params)


def _chain_last(id):
    """The row that holds `id`'s library file now: `id`, or the last substitute put in its place."""
    seen = [id]
    while seen[-1] and len(seen) < 20:
        nid = H._substitute_of(seen[-1])
        if not nid or nid in seen or not H.row_of(nid):
            break
        seen.append(nid)
    return seen[-1]


def _try_row_id(cfg):
    if cfg["kind"] == "movie":
        return H.try_id()
    return _chain_last(cfg["try_id"]) if cfg["try_id"] else ""


def _setup(scn, cfg, need_player=True):
    """(plex, row) of the try row of the scenario's kind, or None after a SKIP/FAIL line."""
    plex = H.Plex()
    id = _try_row_id(cfg)
    if not id:
        if cfg["kind"] == "episode":
            H.say("SKIP", scn, f"pick.json has no '{cfg['try_role']}' entry: an offloaded episode try row is needed "
                  "(role name: E2E_EPISODE_TRY_ROLE)")
        else:
            H.say("FAIL", scn, "no try row in pick.json")
        return None
    row = H.row_of(id)
    if not row:
        H.say("FAIL", scn, "try row is not in the state DB")
        return None
    if row.get("kind") and row["kind"] != cfg["kind"]:
        H.say("SKIP", scn, f"the try row is a {row['kind']}, not a {cfg['kind']}")
        return None
    if need_player and not H.player_client(plex):
        H.say("FAIL", scn, "the sandbox player is not listed in /clients (run job 0350 first)")
        return None
    return plex, row


def _pair(scn, need_player=True, cfg=None):
    """(plex, offload Title, control Title, cfg) or None after a SKIP/FAIL line."""
    cfg = cfg or _cfg()
    s = _setup(scn, cfg, need_player)
    if not s:
        return None
    plex, row = s
    ep = cfg["kind"] == "episode"
    crk, clib = cfg["control_rk"], ""
    if not crk and cfg["control_id"]:
        crow = H.row_of(cfg["control_id"])
        if crow and crow.get("state") != "whole":
            H.say("SKIP", scn, "the control row is not whole: a control must be a local file")
            return None
        crk = str((crow or {}).get("rating_key") or "")
        clib = (crow or {}).get("lib_path") or ""
    if not crk:
        H.say("SKIP", scn, f"no control title: set {'E2E_CONTROL_EPISODE_RK' if ep else 'E2E_CONTROL_RK'} (or a "
              f"'{'control_episode' if ep else 'control'}' entry in pick.json) to a local {cfg['kind']} of the same "
              "container and video codec as the try row")
        return None
    if not row.get("rating_key"):
        H.say("FAIL", scn, "the try row has no Plex rating key")
        return None
    why = _control_not_whole(plex, crk, clib)
    if why:
        H.say("SKIP", scn, f"the control is not whole: {why}")
        return None
    if str(row["rating_key"]) == crk:
        H.say("FAIL", scn, "the control is the try row itself")
        return None
    om, cm = _meta(plex, row["rating_key"]), _meta(plex, crk)
    if not cm:
        H.say("FAIL", scn, "the control title is not in Plex")
        return None
    for label, md in (("try row", om), ("control", cm)):
        if md.get("type") and md["type"] != cfg["kind"]:
            H.say("SKIP", scn, f"the {label} is a {md['type']} in Plex, not a {cfg['kind']}")
            return None
    if not same_family(om, cm):
        H.say("SKIP", scn, f"the control is not the same family as the try row (offload {media_family(om)}, "
              f"control {media_family(cm)}): pick a control of the same container and video codec")
        return None
    return plex, Title("offload", row["rating_key"], row), Title("control", crk, lib=clib), cfg


def _control_not_whole(plex, crk, lib=""):
    """Why the control (rating key `crk`) is not a whole local file, or "" when it is: no state-DB row for it that
    is not whole, and its library file here is not a link."""
    try:
        states = [r[0] for r in H.dbro().execute("select state from files where rating_key=?", (crk,))]
    except Exception:
        states = []
    if any(x != "whole" for x in states):
        return "the state DB holds a row for it that is not whole"
    f = _disk_file(plex, Title("control", crk, lib=lib))
    if f and os.path.islink(f):
        return "its library file is a link (an offloaded title)"
    return ""


def _lib_of(plex, t):
    """The title's library path as the runner and the arr see it, or ""."""
    if t.row and t.row.get("lib_path"):
        return t.row["lib_path"]
    if t.lib:
        return t.lib
    try:
        r = H.dbro().execute("select lib_path from files where rating_key=? order by updated_ts desc limit 1",
                             (t.rk,)).fetchone()
    except Exception:
        r = None
    if r and r[0]:
        return r[0]
    return (H._part(_meta(plex, t.rk)) or {}).get("file") or ""


def _disk_file(plex, t):
    """The title's library file on this host (the link for an offloaded row), when it is on exactly one disk."""
    mods = H._offload_mods()
    if not mods:
        return None
    paths = mods[0]
    src = _lib_of(plex, t)
    d = paths.disk_paths(src, paths.parse_path_map(os.environ.get("TIERING_PATH_MAP"))) if src else []
    return d[0] if len(d) == 1 else None


def _local_range_sha(path, start, length):
    """SHA-256 of a byte range of a real local file (not a link), or None."""
    if not path or os.path.islink(path) or not os.path.isfile(path):
        return None
    h, n = hashlib.sha256(), 0
    try:
        with open(path, "rb") as f:
            f.seek(start)
            while n < length:
                b = f.read(min(H.MIB, length - n))
                if not b:
                    break
                h.update(b)
                n += len(b)
    except OSError:
        return None
    return h.hexdigest() if n == length else None


def _begin(scn, plex, t, offset_ms=None):
    """Start a play of the title. Without an offset, the offloaded row through the harness's own start (near
    the end of the head) and the control a minute in; with one, there."""
    if H.my_session(plex):
        _stop(plex)
    if t.row is not None and offset_ms is None:
        return H._begin(scn, plex, t.row) is not None
    off = 60_000 if offset_ms is None else int(offset_ms)
    st, _, _ = H.play(plex, t.rk, off, H.server_url())
    ok = st == 200 and H.wait_session(plex, t.rk, 120) is not None
    H.say("INFO", scn, f"{t.label} play started at {off // 1000}s: {'yes' if ok else 'NO'} (HTTP {st})")
    return ok


def _stop(plex):
    """Stop the sandbox player. A stop makes the player send its last position, which Plex writes into the title's
    watched state: for each title this run holds a watched record for, the state its own play made is noted in
    that record first (_note_play), so the undo can show the change is the harness's."""
    for rk in list(_OWN):
        _note_play(plex, rk)
    H._stop_and_wait(plex)


def _w(cfg, want=None):
    """Seconds a wait may take: `want` (default E2E_WAIT_S), cut to what is left of this side's share of the cap."""
    left = cfg.get("end", time.time() + 10 ** 6) - time.time()
    return max(0, min(want if want is not None else H._wait_s(), left))


def _report(scn, off, ctl, worse=None, optional=()):
    for name, (a, b, v) in compare_all(off, ctl, worse).items():
        H.say(line_kind(name, a, b, v, optional), scn, side_by_side(name, a, b, v))


def _run_pair(scn, fn, worse=None, need_player=True, kind="movie", optional=(), split=0.55, cap=None,
              remote=False, touches=True):
    """The A/B run: `fn(plex, title, cfg)` on the offloaded row, then on the control, inside the cap (the
    offload side may use `split` of it). `cfg["shared"]` carries what the offload side chose to the control.
    Each title's watched state is snapshotted first and put back (and read back) after. `remote` marks a
    scenario that only proves something when the try row is not whole (its bytes are partly remote): on a whole
    row it is a SKIP. `touches` (the default) is a scenario that changes watched state: it is a SKIP, before
    anything runs on either title, when a title is already watched or in progress or an episode's show deletes
    episodes after playing. Without `touches` (read-only) a change found after the run is reported, never undone."""
    p = _pair(scn, need_player, _cfg(kind))
    if not p:
        return
    plex, off, ctl, cfg = p
    if remote and off.row.get("state") == "whole":
        H.say("SKIP", scn, "the try row is whole: nothing of it is remote, so the run would prove the Plex side only "
              "(offload the try row first)")
        return
    why = _touch_blocker(plex, [off, ctl], cfg["kind"]) if touches else ""
    if why:
        H.say("SKIP", scn, why)
        return
    cap = cap or cfg["cap_s"]
    t0, ev0, shared, res = time.time(), H.events_size(), {}, {}
    H.say("INFO", scn, f"try row state at the start: {off.row['state']}")
    for t, end in ((off, t0 + cap * split), (ctl, t0 + cap - 90)):
        res[t.label] = _guarded(plex, scn, t, lambda t=t, end=end: fn(plex, t, dict(cfg, scn=scn, shared=shared, end=end)),
                                need_player, strict=touches)
        if res[t.label] is None:  # the function said SKIP itself (or the state could not be read)
            return
    _report(scn, res["offload"], res["control"], worse, optional)
    H._end(scn, off.row["id"], t0, ev0)
    H.say("INFO", scn, f"runtime {int(time.time() - t0)} s of a {cap} s cap")


def _say_all(scn, out, optional=()):
    for name, o in out.items():
        kind = ("INFO" if o.value == NOT_COMPARED else "PASS") if o.ok else ("INFO" if name in optional else "FAIL")
        H.say(kind, scn, f"{name}: {_fmt(o)}")


def _run_single(scn, fn, kind="movie", need_player=False, cap=None, optional=(), touches=True):
    """`fn` on the offloaded row alone (no control), inside its own cap."""
    cfg = _cfg(kind)
    s = _setup(scn, cfg, need_player)
    if not s:
        return
    plex, row = s
    if not row.get("rating_key"):
        H.say("FAIL", scn, "the try row has no Plex rating key")
        return
    why = _touch_blocker(plex, [Title("offload", row["rating_key"], row)], cfg["kind"]) if touches else ""
    if why:
        H.say("SKIP", scn, why)
        return
    cap = cap or cfg["cap_s"]
    t0, ev0 = time.time(), H.events_size()
    H.say("INFO", scn, f"try row state at the start: {row['state']}")
    t = Title("offload", row["rating_key"], row)
    out = _guarded(plex, scn, t, lambda: fn(plex, t, dict(cfg, scn=scn, shared={}, end=t0 + cap - 60)), need_player,
                   strict=touches)
    if out is None:
        return
    _say_all(scn, out, optional)
    H._end(scn, row["id"], t0, ev0)
    H.say("INFO", scn, f"runtime {int(time.time() - t0)} s of a {cap} s cap")


def _poll(fn, timeout, gap=3):
    end = time.time() + timeout
    while True:
        v = fn()
        if v or time.time() >= end:
            return v
        time.sleep(gap)


def _session_md(plex):
    """The server's /status/sessions entry of the sandbox player, or None."""
    for m in plex.mc("/status/sessions").get("Metadata") or []:
        if (m.get("Player") or {}).get("machineIdentifier") == H.PLAYER:
            return m
    return None


def _sample(plex, rk, secs, gap=3, done=None):
    """[(time, position ms or None)] of the player's session of `rk`, every `gap` s for at most `secs` s, or
    until `done(samples)` says so."""
    out, end = [], time.time() + secs
    while True:
        s = H.my_session(plex)
        out.append((time.time(), s["vo"] if s and s["rk"] == str(rk) else None))
        if time.time() >= end or (done is not None and done(out)):
            return out
        time.sleep(gap)


def _timeline_body(plex):
    """The player's own timeline answer, through the server's player proxy; b"" when it cannot be had."""
    st, body = plex.raw("/player/timeline/poll", {"wait": 0, "commandID": plex.next_cmd()},
                        {"X-Plex-Target-Client-Identifier": H.PLAYER}, timeout=10)
    return body if st == 200 else b""


def _timeline(plex):
    """(state, position ms or None) from the player's own timeline."""
    return parse_timeline(_timeline_body(plex))


def _req(plex, method, path, params=None, headers=None, timeout=30):
    """(status, parsed JSON or None) of a request with our own client headers. Never raises."""
    url = plex.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
    h = {"Accept": "application/json", "X-Plex-Token": plex.token}
    h.update(headers or {})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method=method, headers=h), timeout=timeout) as r:
            body, st = r.read(8 << 20), r.status
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, OSError, http.client.HTTPException):
        return 0, None
    try:
        return st, (json.loads(body) if body else None)
    except ValueError:
        return st, None


def _download(plex, path, params=None, rng=None, limit=None, budget=600, client="e2e-parity-download",
              sink=None, extra=None, tick=None):
    """GET `path` as a download client does and stream the body through a hash (and into `sink` when given):
    {status, content_range, length, n, sha, secs, complete, error}. `rng` (first, last) asks for a byte range;
    `limit` stops after that many bytes even when the server sends more; `budget` s stops the download
    (error "budget"); `tick(n)` is called about once a minute."""
    u = urllib.parse.urlparse(plex.base)
    https = u.scheme == "https"
    conn = (http.client.HTTPSConnection if https else http.client.HTTPConnection)(
        u.hostname, u.port or (443 if https else 80), timeout=max(30, min(budget, H._wait_s())))
    hd = {"X-Plex-Token": plex.token, "X-Plex-Client-Identifier": client}
    if rng:
        hd["Range"] = f"bytes={rng[0]}-{rng[1]}"
    hd.update(extra or {})
    out = {"status": 0, "content_range": "", "length": None, "n": 0, "sha": "", "secs": 0, "complete": False,
           "error": "", "zero": 0}
    t0, h, n, zero = time.time(), hashlib.sha256(), 0, 0
    last = t0
    try:
        conn.request("GET", path + ("?" + urllib.parse.urlencode(params) if params else ""), headers=hd)
        r = conn.getresponse()
        out.update(status=r.status, content_range=r.getheader("Content-Range") or "",
                   length=_int(r.getheader("Content-Length"), None))
        while r.status in (200, 206) and (limit is None or n < limit):
            if time.time() - t0 > budget:
                out["error"] = "budget"
                break
            b = r.read(H.MIB if limit is None else min(H.MIB, limit - n))
            if not b:
                break
            h.update(b)
            n += len(b)
            zero += 0 if any(b) else 1
            if sink is not None:
                sink.write(b)
            if tick is not None and time.time() - last >= 60:
                tick(n)
                last = time.time()
    except (OSError, http.client.HTTPException) as e:
        out["error"] = type(e).__name__
    finally:
        conn.close()
    want = limit if limit is not None else out["length"]
    out.update(n=n, sha=h.hexdigest(), secs=round(time.time() - t0, 1), zero=zero)
    out["complete"] = not out["error"] and out["status"] in (200, 206) and (want is None or n == want)
    return out


def _hls_pull(plex, rk, off_s, kbps, budget, n_segs=3):
    """A server transcode of `rk` from `off_s` at `kbps`, pulled as Plex Web pulls it (the decision, the start
    playlist, the media playlist, `n_segs` segments): {started, status, segs [(duration, bytes)], first (s to the
    first real segment), decision}. The media playlist lists the whole title from 0 with #EXT-X-START at the
    offset, and Plex fills only the segments from there (hls_start_index; 0885 asked them before they were encoded,
    0890 asked segment 0 for 120 s). A segment counts once it is bigger than HLS_EMPTY_SEG (Plex answers one it has
    not encoded yet at once with a lone TS packet). Always stops the session."""
    sid = "e2e-" + uuid.uuid4().hex[:20]
    hdr = {"X-Plex-Client-Identifier": "e2e-parity-transcode", "X-Plex-Session-Identifier": sid,
           "X-Plex-Product": "Plex Web", "X-Plex-Platform": "Chrome", "X-Plex-Device": "Linux"}
    base = "/video/:/transcode/universal/"
    params = {"path": f"/library/metadata/{rk}", "mediaIndex": 0, "partIndex": 0, "protocol": "hls",
              "offset": int(off_s), "copyts": 1, "fastSeek": 1, "directPlay": 0, "directStream": 0,
              "directStreamAudio": 0, "location": "lan", "hasMDE": 1, "session": sid, "X-Plex-Platform": "Chrome",
              "maxVideoBitrate": int(kbps), "videoResolution": "1280x720", "videoQuality": 60}
    out = {"started": False, "status": 0, "segs": [], "first": None, "decision": "", "start_seg": None}
    t0 = time.time()
    end = t0 + budget
    try:
        plex.raw(base + "decision", params, hdr, timeout=60)  # Plex Web asks first; later starts need it
        st, body = plex.raw(base + "start.m3u8", params, hdr, timeout=120)
        out["status"] = st
        variants = [u for _, u in parse_hls(body)] if st == 200 else []
        if not variants:
            return out
        out["started"] = True
        vpath = variants[0] if variants[0].startswith("/") else base + variants[0]
        vdir = vpath.split("?")[0].rsplit("/", 1)[0] + "/"
        segs, i0 = [], 0
        while time.time() < end and len(segs) < i0 + n_segs:
            st, body = plex.raw(vpath, None, hdr, timeout=60)
            segs = parse_hls(body) if st == 200 else []
            i0 = hls_start_index(body, segs) if segs else 0
            if len(segs) < i0 + n_segs:
                time.sleep(3)
        out["start_seg"] = i0
        got = 0
        for dur, uri in segs[i0:i0 + n_segs + HLS_SPARE_SEGS]:
            if got >= n_segs:
                break
            nb, seg_end = 0, min(end, time.time() + HLS_SEG_WAIT_S)
            while time.time() < seg_end and not nb:
                st, body = plex.raw(uri if uri.startswith("/") else vdir + uri, None, hdr, timeout=120)
                nb = len(body) if st == 200 and len(body) > HLS_EMPTY_SEG else 0
                if not nb:
                    time.sleep(3)
            if nb and out["first"] is None:
                out["first"] = round(time.time() - t0, 1)
            got += 1 if nb else 0
            out["segs"].append((dur, nb))
        mine = [x for x in plex.mc("/transcode/sessions").get("TranscodeSession") or [] if sid in str(x.get("key") or "")]
        out["decision"] = str((mine[0] if mine else {}).get("videoDecision") or "")
    finally:
        plex.raw(base + "stop", {"session": sid}, hdr, timeout=30)
    return out


def _items(plex, md, kind):
    """How many library items Plex holds for the item of `md`: 1 unless a scan made a duplicate; -1 unknown."""
    if not md:
        return -1
    if kind == "episode":
        gp = md.get("grandparentRatingKey")
        return same_item_count("episode", md, plex.mc(f"/library/metadata/{gp}/allLeaves").get("Metadata")) if gp else -1
    sec, g = md.get("librarySectionID"), md.get("guid")
    if sec is None or not g:
        return -1
    return same_item_count("movie", md, plex.mc(f"/library/sections/{sec}/all", {"type": PLEX_TYPE["movie"], "guid": g})
                           .get("Metadata"))


def _replace_facts(plex, rk, kind):
    """What replace_checks reads about the item: its parts (base name, size, available), markers, match,
    watched count, and how many library items hold it."""
    md = _meta(plex, rk, includeMarkers=1, checkFiles=1)
    parts = [p for m in md.get("Media") or [] for p in m.get("Part") or []]
    bases = [(os.path.basename(p.get("file") or ""), H._int(p.get("size")),
              p.get("exists") not in (False, 0, "0") and p.get("accessible") not in (False, 0, "0")) for p in parts]
    return {"found": bool(md), "items": _items(plex, md, kind), "views": H._int(md.get("viewCount")),
            "markers": len(md.get("Marker") or []), "guid": md.get("guid") or "", "bases": bases,
            "part_base": bases[0][0] if bases else "", "part_size": bases[0][1] if bases else 0}


SCAN_DID_NOT_RUN = -1
SCAN_TIERFS_DOWN = -2
SCAN_WHY = {SCAN_DID_NOT_RUN: "another scan of the section is running, or the scan cannot be shown to have run, or "
                              "no time was left",
            SCAN_TIERFS_DOWN: "tierfs is not healthy (a scan while it is down marks items unavailable)"}


def _section_dir(plex, sec):
    return next((x for x in plex.mc("/library/sections").get("Directory") or [] if str(x.get("key")) == str(sec)), {})


def _refreshing(plex, sec):
    return bool(_section_dir(plex, sec).get("refreshing"))


def _tierfs_ok(scn, what):
    """True when tierfs is healthy. Else a SKIP line naming what was not run, and False: the repo rule is that
    nothing scans or rescans while tierfs is unhealthy (the links dangle, Plex marks the items unavailable and an
    empty-trash would delete them with their watched state)."""
    if H.tierfs_healthy():
        return True
    H.say("SKIP", scn, f"tierfs is not healthy: {what} was not run")
    return False


def _plex_refresh(plex, sec, folder, rk=None):
    """Ask Plex to scan one folder (and refresh the item `rk`), only while tierfs is healthy. False, with nothing
    sent, when it is not."""
    if not H.tierfs_healthy():
        return False
    if sec and folder:
        plex.call("GET", f"/library/sections/{sec}/refresh", {"path": folder}, timeout=60)
    if rk:
        plex.call("PUT", f"/library/metadata/{rk}/refresh")
    return True


def _scan_folder(plex, sec, folder, timeout):
    """Ask Plex to scan one folder of a section and wait (at most `timeout` s) for the scan to end. The HTTP
    status, SCAN_TIERFS_DOWN when tierfs is not healthy (nothing is sent), or SCAN_DID_NOT_RUN when the scan
    cannot be shown to have run: no time left, another scan of the section already running (ours would be
    folded into it), `refreshing` never cleared, or no proof of a scan at all. The proof is `refreshing` seen
    true, or the section's `scannedAt` moving past its value before the request: a request queued behind another
    section's scan, or dropped, shows neither and is not a scan."""
    if timeout <= 0:
        return SCAN_DID_NOT_RUN
    if not H.tierfs_healthy():
        return SCAN_TIERFS_DOWN
    d0 = _section_dir(plex, sec)
    if d0.get("refreshing"):
        return SCAN_DID_NOT_RUN
    before = H._int(d0.get("scannedAt"))
    st = plex.call("GET", f"/library/sections/{sec}/refresh", {"path": folder}, timeout=60)[0]
    if st != 200:
        return st
    end, seen = time.time() + timeout, False
    while True:
        d = _section_dir(plex, sec)
        ref = bool(d.get("refreshing"))
        seen = seen or ref
        if not ref and (seen or H._int(d.get("scannedAt")) > before):
            break
        if time.time() >= end:
            return SCAN_DID_NOT_RUN
        time.sleep(3)
    time.sleep(20)
    return st


# ---- safety: the pending-undo record, the titles a scenario may touch, replaying a killed run ---------------
#
# A kill (the watchdog's SIGTERM, a closed docker exec, a SIGKILL) must not leave real data changed. plex_e2e turns
# SIGTERM and SIGHUP into an exception so every `finally` here runs, but a SIGKILL runs nothing, so nothing below
# leans on a `finally`:
#   1. Each change that has an undo writes that undo to a file under /state/sync-test/ BEFORE it is made. A record
#      that cannot be written means the change is not made.
#   2. One routine per kind of record undoes it: _restore_state (watched), _put_selection (selection), _undo_srt
#      (srt), _drop_queue (queue), _undo_replace (link). A scenario's own cleanup and the next run's replay call the
#      same routine. Each looks at what is there first and does only what is left to do, so it can run again after
#      a kill at any point of the change or of an earlier undo, any number of times.
#   3. A record is cleared only after its undo was read back from the real thing (Plex, the arr, the disk). An undo
#      that cannot be shown done leaves its record; the next run replays it before it does anything else, and stops
#      if it cannot.
#   4. plex_e2e holds an exclusive lock for the whole run and the file is written only under it (_journal_save): a
#      run without the lock writes no record (so it makes no change that needs one), replays none and drops none.
#   5. An undo that changes what the account holder sees (watched state, progress, the stream chosen) is sent only
#      on proof that the harness made the very change it finds: a state or a choice the harness wrote into the
#      record as its own (_note_own, _note_play, a selection record's `set`), or a completed view the server's
#      history gives to a harness device (_own_views). When a change happened is never proof, in a run or in a
#      replay, and a source that cannot be read (the item, the sessions, the history, the device list) is no proof
#      either. Without proof nothing is sent, the record stays, and the line says FAIL "needs owner" with the
#      reason and what to do (the run ends non-zero; `discard-undo` drops a record the owner has dealt with).

AUTODEL = ("autoDeletionItemPolicyWatchedLibrary", "autoDeletionItemPolicyUnwatchedLibrary")
WINDOW_SLACK_S = 120  # clock difference allowed between this container and the Plex server
OWN_PLAY_S = 60  # how far a play of the harness's own may move a title's state past the harness's note of it
NEEDS_OWNER = "needs owner: "  # starts the reason of an undo that was not sent for want of proof
ARR_FOLLOW_S = 300  # how long the arr gets to list the original path again after the link is back
ARR_SETTLE_S = 10  # the second look at the arr's path while an all-items refresh of its own runs
PLEX_FOLLOW_S = 180  # how long Plex gets to list the original name again after its scan
SRT_GONE_S = 90  # how long Plex gets to drop the stream of a removed subtitle after its scan
SRT_TMP = ".e2e-{}.srt.tmp"  # the written subtitle's first name, hidden, beside the place it goes to


def _journal_file():
    return H.pending_undo_file()


class _Cleanup:
    """Cleanup steps run one after the other, each in its own try: a step that raises, even with a BaseException
    (a KeyboardInterrupt, a kill's Interrupted), does not skip the steps after it. `done()` raises the first
    BaseException that is not an Exception once every step has run, so a kill still ends the run. A kill that
    lands between two steps is not caught here: the records it leaves are replayed by the next run."""

    def __init__(self):
        self.held = None

    def _hold(self, e):
        if not isinstance(e, Exception) and self.held is None:
            self.held = e

    def run(self, fn, on_error=None):
        """fn(); when it raises, on_error(exception) (None when not given). A kill that lands inside on_error is
        held like one inside fn, and on_error is run once more (plex_e2e raises on the first signal only)."""
        try:
            return fn()
        except BaseException as e:  # each step must run; a kill is raised again in done()
            self._hold(e)
            for _ in (1, 2):
                try:
                    return on_error(e) if on_error else None
                except BaseException as e2:
                    self._hold(e2)
            return None

    def done(self):
        if self.held is not None:
            raise self.held


_OWN = {}  # rating key -> key of the watched record of the scenario that changes that title's state right now


def journal_read():
    """The pending undos. [] when there is no file; ValueError when the file is there and unreadable (a run must
    not go on past a record it cannot read)."""
    try:
        with open(_journal_file()) as f:
            d = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        raise ValueError("the pending-undo file cannot be read") from e
    if not isinstance(d, list):
        raise ValueError("the pending-undo file is not a list")
    return [e for e in d if isinstance(e, dict) and e.get("key")]


def _journal_save(entries):
    """Write the whole list: to a second file that is synced, then renamed over the first, so a kill at any point
    leaves the old list or the new one. Only under the run lock (an OSError without it): a run that does not hold it
    could write while another run replays."""
    if not H.run_lock_held():
        raise PermissionError("the run lock is not held")
    path = _journal_file()
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(entries, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def journal_add(entry):
    """Record an undo before the change it undoes. The record's key, or None when it could not be written (the
    file, or the run lock is not held): the caller then must not make the change."""
    try:
        es = journal_read()
        key = uuid.uuid4().hex[:12]
        es.append(dict(entry, key=key, ts=time.time()))
        _journal_save(es)
        return key
    except (OSError, ValueError):
        return None


def journal_update(key, **fields):
    """Add `fields` to the record `key`, before the step they describe is made. False when not written: the caller
    then must not make that step."""
    try:
        _journal_save([dict(e, **fields) if e.get("key") == key else e for e in journal_read()])
        return True
    except (OSError, ValueError):
        return False


def journal_clear(key):
    """Drop the record `key`, once its undo was read back. False when the file could not be written: the record
    stays and the next run replays it (every undo can run again)."""
    if not key:
        return True
    try:
        _journal_save([e for e in journal_read() if e.get("key") != key])
        return True
    except (OSError, ValueError):
        return False


def _journal_get(key):
    """The record `key` as it is on disk; None when there is none or the file cannot be read."""
    try:
        return next((e for e in journal_read() if key and e.get("key") == key), None)
    except ValueError:
        return None


def _on(v):
    return v is not None and str(v).strip().lower() not in ("", "0", "false", "none")


def autodelete_on(show, settings):
    """Why Plex may delete episodes after they are watched: a show setting (`show`, its metadata) or a library
    setting (`settings`, the section's prefs) among AUTODEL that is not off. "" when none is on."""
    bad = [f"show {k}" for k in AUTODEL if _on((show or {}).get(k))]
    bad += [f"library {x['id']}" for x in settings or []
            if isinstance(x, dict) and x.get("id") in AUTODEL and _on(x.get("value"))]
    return ", ".join(bad)


def _autodelete_reason(plex, md):
    """Why an episode's show or library may delete episodes after playing, or where that cannot be read (both
    block a run: marking a real episode watched could then delete its file). "" when it is off."""
    gp, sec = md.get("grandparentRatingKey"), md.get("librarySectionID")
    if not gp or sec is None:
        return "show or library is not known: whether Plex deletes episodes after playing cannot be checked"
    show = _meta(plex, gp)
    st, doc = plex.call("GET", f"/library/sections/{sec}/prefs")
    settings = ((doc or {}).get("MediaContainer") or {}).get("Setting") if st == 200 else None
    if not show or settings is None:
        return "show or library settings cannot be read: whether Plex deletes episodes after playing is not known"
    why = autodelete_on(show, settings)
    return f"has 'Delete episodes after playing' on ({why}): marking an episode watched could delete its file" if why else ""


def _touch_blocker(plex, titles, kind):
    """Why a scenario that changes watched state must not run on `titles` ("" when it may). A title already
    watched or in progress cannot be put back exactly (Plex sets no lastViewedAt, and each restore adds scrobbles
    to its plex.tv-synced history), and an episode whose show deletes episodes after playing could lose its file."""
    for t in titles:
        snap = _read_state(plex, t.rk)
        if snap is None:
            return f"the {t.label} title's watched state cannot be read: nothing was run"
        if snap["count"] or snap["offset"] or snap["last"]:
            return (f"the {t.label} title is already watched or in progress: its history cannot be put back exactly, "
                    "so it is never touched (pick an unwatched title)")
        if kind == "episode":
            why = _autodelete_reason(plex, _meta(plex, t.rk))
            if why:
                return f"the {t.label} episode {why}"
    return ""


def _chosen(plex, rk, idx):
    """The id of the selected audio (idx 1) or subtitle (idx 2) stream of `rk`, "0" for none; None when the item
    cannot be read (which is not "none selected")."""
    streams = H._streams(plex, rk)
    return H._selected(streams[idx]) if streams[0] else None


def _put_selection(plex, pid, rk, which, sid, ours=()):
    """Put a part's audio or subtitle selection (`which` "audio" | "subtitle"; "0" is none) back to `sid`, check
    the status and read it back. (ok, why). Nothing is sent when it already reads back as `sid`: each PUT stores
    the choice as the account's own lasting preference for the part, so none is made that is not needed. And it is
    sent only over a choice the harness made: `ours` are the stream ids it chose (written to the record, as `set`,
    before it chose them). Any other selection is someone's own choice since: it is left, and the record stays
    ("needs owner"). An item that cannot be read is left too."""
    if not pid:
        return False, "no part id"
    field, idx = ("audioStreamID", 1) if which == "audio" else ("subtitleStreamID", 2)
    now = _chosen(plex, rk, idx)
    if now is None:
        return False, "the title's streams cannot be read: nothing was sent"
    if now == str(sid):
        return True, ""
    if now not in {str(x) for x in ours or ()}:
        return False, (f"{NEEDS_OWNER}the {which} stream selected now is not the one this harness chose, so it is "
                       "someone's own choice: nothing was sent. Pick the stream wanted in Plex, then drop the record "
                       "with discard-undo")
    st = plex.call("PUT", f"/library/parts/{pid}", {field: sid, "allParts": 1})[0]
    back = _poll(lambda: _chosen(plex, rk, idx) == str(sid), 20)
    if 200 <= st < 300 and back:
        return True, ""
    return False, (f"HTTP {st}" if not 200 <= st < 300 else "") + ("" if back else "; the selection read back differs")


def replay_pending():
    """Replay the undos an earlier, killed run left, before anything else. True when none is left. Each record goes
    only after its undo was read back (_replay_one); one that is not shown to be the harness's to undo stays, with
    a FAIL line that says "needs owner". Nothing is replayed without the run lock: the records may be
    those of a run that is still live. A kill ends the replay after the record in hand, and the rest stay for the
    next run: each undo may wait minutes, and a watchdog that sent SIGTERM sends SIGKILL next."""
    try:
        entries = journal_read()
    except ValueError:
        H.say("FAIL", "pending-undo", "the pending-undo file cannot be read: nothing was run")
        return False
    if not entries:
        return True
    if not H.run_lock_held():
        H.say("FAIL", "pending-undo", f"{len(entries)} undo(s) are left by an earlier run and the run lock is not held "
              "(they may be those of a run that is still live): nothing was replayed or run")
        return False
    plex, ok_all, cl = H.Plex(), True, _Cleanup()
    H.say("INFO", "pending-undo", f"{len(entries)} undo(s) left by an earlier run: replayed first")
    for n, e in enumerate(entries):  # a record that raises does not stop the others; a kill does, and is raised below
        if cl.held is not None:
            cl.run(lambda n=n: H.say("INFO", "pending-undo", f"interrupted: {len(entries) - n} undo(s) were not "
                                     "replayed and stay for the next run"))
            break
        ok, why = cl.run(lambda e=e: _replay_one(plex, e), lambda x: (False, type(x).__name__)) or (False, "interrupted")
        if ok and not cl.run(lambda e=e: journal_clear(e["key"])):
            ok, why = False, "it was put back, but its record could not be cleared"
        if ok:
            cl.run(lambda e=e: H.say("INFO", "pending-undo", f"replayed {e.get('type')}"))
        else:
            ok_all = False
            cl.run(lambda e=e, why=why: H.say("FAIL", "pending-undo", f"{e.get('type')} NOT replayed: {why}"))
    cl.done()
    return ok_all


def _age(ts):
    s = max(0, int(time.time() - float(ts or 0)))
    return f"{s // DAY}d {s % DAY // 3600}h" if s >= DAY else f"{s // 3600}h {s % 3600 // 60}m"


def cmd_pending_undo(args):
    """`pending-undo`: list the undos an earlier run left (key, kind, age; ids on DETAIL lines). Replays nothing."""
    try:
        entries = journal_read()
    except ValueError as e:
        H.say("FAIL", "pending-undo", f"{e}: fix or move it by hand, or `discard-undo all`")
        return 3
    H.say("INFO", "pending-undo", f"{len(entries)} undo record(s) left by an earlier run")
    for e in entries:
        H.say("INFO", "pending-undo", f"{e['key']} {e.get('type')} written {_age(e.get('ts'))} ago")
        H.detail("pending-undo " + e["key"] + " " + " ".join(f"{k}={e[k]}" for k in ("id", "rk", "qid") if e.get(k)))
    return 0


def cmd_discard_undo(args):
    """`discard-undo <key>...` (or `all`): drop undo records WITHOUT replaying them, once what they undo was put
    right by hand. `all` on a file that cannot be read moves it aside (kept, as <file>.discarded-<time>)."""
    keys = set(args)
    if not keys:
        H.say("FAIL", "discard-undo", "name the keys to drop (see pending-undo), or all")
        return 2
    if not H.run_lock_held():
        H.say("FAIL", "discard-undo", "the run lock is not held: nothing was dropped")
        return 3
    path = _journal_file()
    try:
        entries = journal_read()
    except ValueError as e:
        if keys != {"all"}:
            H.say("FAIL", "discard-undo", f"{e}: only `discard-undo all` moves it aside")
            return 3
        try:
            os.replace(path, f"{path}.discarded-{int(time.time())}")
        except OSError as x:
            H.say("FAIL", "discard-undo", f"the unreadable file could not be moved aside ({type(x).__name__})")
            return 3
        H.say("INFO", "discard-undo", "the unreadable pending-undo file was moved aside")
        return 0
    drop = [e for e in entries if "all" in keys or e["key"] in keys]
    missing = keys - {"all"} - {e["key"] for e in drop}
    try:
        _journal_save([e for e in entries if e not in drop])
    except OSError as x:
        H.say("FAIL", "discard-undo", f"the pending-undo file could not be written ({type(x).__name__})")
        return 3
    H.say("INFO", "discard-undo", f"{len(drop)} record(s) dropped without being replayed"
          + (f"; {len(missing)} key(s) not found" if missing else ""))
    left = [e["key"] for e in drop if e.get("type") == "srt"
            and any(e.get(k) and os.path.lexists(e[k]) for k in ("tmp", "path"))]
    if left:  # dropping a record removes no file, and nothing names the file after this: its name goes to DETAIL
        for e in drop:
            if e["key"] in left:
                H.detail("discard-undo " + e["key"] + " " + " ".join(
                    f"{k}={e[k]}" for k in ("tmp", "path") if e.get(k) and os.path.lexists(e[k])))
        H.say("INFO", "discard-undo", f"{len(left)} dropped subtitle record(s) named a file that is still on disk "
              f"({', '.join(left)}): nothing removes it now, remove it by hand (its name is on the DETAIL line)")
    return 1 if missing else 0


def _our_srt(path, ino=None):
    """Is the file at `path` the subtitle this harness wrote? A regular file (a link is never followed), small,
    holding our cue near its start, and the inode recorded when it was written (when one was)."""
    import stat
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1 << 20 or (ino is not None and st.st_ino != ino):
            return False
        return MARKER.encode() in os.read(fd, 4096)
    except OSError:
        return False
    finally:
        os.close(fd)


def _small_file(path):
    """The size of the regular file at `path` when it is one of at most 1 MiB (a link is never followed), else
    None."""
    import stat
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_size if stat.S_ISREG(st.st_mode) and st.st_size <= 1 << 20 else None


def _own_tmp(tmp, path):
    """Is `tmp` the first name of a subtitle this harness wrote? A name of our own pattern beside the subtitle
    path (it is in the pending-undo record before the file is made, so a file there is ours whatever it holds
    yet), and a small regular file, never a link."""
    name = os.path.basename(tmp)
    pre, _, post = SRT_TMP.partition("{}")
    return (os.path.dirname(tmp) == os.path.dirname(path) and name.startswith(pre) and name.endswith(post)
            and _small_file(tmp) is not None)


def _write_srt(rec, text, key):
    """Put our subtitle at rec["path"] with no moment at which a kill leaves a file there that cannot be told to be
    ours, and never over another file. `rec` is the pending-undo record `key` as it is on disk; each step is
    written to it before it is made, and to `rec`.
      - the text goes to rec["tmp"], a hidden name of our own beside the path, made only when nothing has it;
      - the finished file's inode is recorded;
      - the file gets its name by a hard link, which fails when something stands there, and the first name goes.
    Where the file system has no hard links, the name is taken first by an empty file, made only when nothing
    stands there (recorded as `direct`), and the finished file is moved over that empty file of our own.
    Raises OSError when a step cannot be made: the record's undo (_undo_srt) removes what was made."""
    srt, tmp = rec["path"], rec["tmp"]
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
        ino = os.fstat(f.fileno()).st_ino
    if not journal_update(key, ino=ino):
        raise OSError("the pending-undo record could not be written")
    rec["ino"] = ino
    try:
        os.link(tmp, srt)
    except FileExistsError:
        raise
    except OSError:
        if not journal_update(key, direct=True):
            raise OSError("the pending-undo record could not be written") from None
        rec["direct"] = True
        try:
            os.close(os.open(srt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
        except OSError:
            # no empty file of ours took the name (something stands there, or none could be made): the record must
            # not say one did, or the undo would take an empty file that is there for the harness's own
            rec["direct"] = False
            journal_update(key, direct=False)
            raise
        os.rename(tmp, srt)
        return
    os.unlink(tmp)


def _remove_srt(e):
    """Delete what a subtitle record's run put on disk, and only that. (ok, why); ok when nothing of it is left.
      - its first name, when a file of ours is there (_own_tmp);
      - the file at the subtitle path, when it is the one this harness wrote: a small regular file (never a link)
        with the inode that was recorded before it got that name and our cue in it (_our_srt), or the empty file
        that took the name on a file system without hard links (the record says `direct`).
    A record that has a first name and no inode yet never gave a finished file the name: whatever stands there
    is not ours. Anything that is not ours is left alone, and the record stays for a person to look at."""
    tmp, path, ino = e.get("tmp") or "", e.get("path") or "", e.get("ino")
    if tmp and os.path.lexists(tmp):
        if not _own_tmp(tmp, path):
            return False, "the file at the subtitle's first name is not one this harness wrote: left alone"
        os.unlink(tmp)
    if not os.path.lexists(path):
        return True, ""
    placeholder = bool(e.get("direct")) and _small_file(path) == 0
    if not placeholder and (("tmp" in e and ino is None) or not _our_srt(path, ino)):
        return False, "the file at the subtitle path is not the one this harness wrote: left alone"
    os.unlink(path)
    return True, ""


def _could_be_ours(stream, path):
    """Can an external subtitle stream Plex lists be the file written at `path`? By the file the stream names,
    when it names one; else by the language and codec the path gives (<name>.<language>.<codec>), where a stream
    that names neither can be."""
    name = os.path.basename(path).lower()
    if stream.get("file"):
        return os.path.basename(str(stream["file"])).lower() == name
    parts = name.rsplit(".", 2)
    codec, lang = (parts[-1] if len(parts) > 1 else ""), (parts[-2] if len(parts) > 2 else "")
    c, tag = str(stream.get("codec") or "").lower(), str(stream.get("languageTag") or "").lower()
    return (not c or not codec or c == codec) and (not tag or not lang or tag.split("-")[0] == lang.split("-")[0])


def _srt_stream_gone(plex, e):
    """Has Plex dropped the stream of the subtitle a record's run wrote? A subtitle someone else added since (a
    subtitle manager, the owner) is not waited for:
      - a record that names the stream its run saw (`sid`): that id is no longer listed;
      - a record whose run never saw it: no stream is listed that was not there before the file was written
        (`known`) and that can be the written file's (_could_be_ours).
    False when the item cannot be read (which is not "gone")."""
    pid, subs = _ext_subs(plex, e["rk"])
    if not pid:
        return False
    if e.get("sid"):
        return str(e["sid"]) not in {str(x.get("id")) for x in subs}
    known = {str(k) for k in e.get("known") or ()}
    return not [x for x in subs if str(x.get("id")) not in known and _could_be_ours(x, e.get("path") or "")]


def _undo_srt(plex, e):
    """Undo a subtitle record, for the scenario's own cleanup and for the replay: remove the file this harness
    wrote, have Plex scan its folder, and wait until Plex no longer lists that file's stream (_srt_stream_gone).
    (ok, why); ok only when all of it is shown. The file goes only with a scan that
    tells Plex, so nothing is done while tierfs is not healthy (a file gone with no scan leaves Plex listing a
    stream it cannot read). A scan that did not take leaves the record, and the next run scans again."""
    if not H.tierfs_healthy():
        return False, "tierfs is not healthy: the subtitle file stays until a run can remove it and scan"
    ok, why = _remove_srt(e)
    if not ok:
        return False, why
    if not e.get("sec"):
        return True, ""
    if not _plex_refresh(plex, e["sec"], e.get("folder"), e.get("rk")):
        return False, "the subtitle file is gone, but Plex was not asked to scan (tierfs is not healthy)"
    known = e.get("known")
    if known is None or not e.get("rk"):  # a record of an older run: it names no streams to compare with
        return True, ""
    if not _poll(lambda: _srt_stream_gone(plex, e), SRT_GONE_S):
        return False, ("the subtitle file is gone, but Plex still lists a stream that can be its own (or the item "
                       "cannot be read); if the stream left is another subtitle, drop the record with discard-undo")
    return True, ""


def _replay_one(plex, e):
    """Put back what the record `e` undoes, with the routine the scenario's own cleanup uses. (True, "") done and
    read back; (False, why) not shown done, or not shown to be this harness's to undo ("needs owner"): the record
    stays."""
    kind = e.get("type")
    if kind == "watched":
        return _restore_state(plex, e["rk"], e["snap"], e["key"])
    if kind == "selection":
        bad = []
        for which in ("audio", "subtitle"):
            if e.get(which) is not None:
                ok, why = _put_selection(plex, e.get("pid"), e["rk"], which, e[which], e.get("set") or ())
                if not ok:
                    bad.append(f"{which}: {why}")
        return (not bad), "; ".join(bad)
    if kind == "srt":
        return _undo_srt(plex, e)
    if kind == "queue":
        out = {}
        _drop_queue(plex, e["qid"], e.get("item"), e.get("hdr") or {}, out)
        bad = [f"{k}: {o.value}" for k, o in out.items() if not o.ok]
        return not bad, "; ".join(bad)
    if kind == "link":  # the arr item by the place and identity recorded: the arr may list another path by now
        item, why = _arr_item_by_ref(e.get("arr_ref"))
        if item is None:
            return False, why + ": the link is left where it is"
        return _undo_replace(plex, item, {"id": e["id"]}, e["link"], e.get("dst"), e["path0"], None, ctx=e,
                             key=e["key"])
    return False, "an unknown record"


# -- parity-watched

def _state(plex, rk):
    md = _meta(plex, rk)
    return H._int(md.get("viewCount")), H._int(md.get("viewOffset"))


def _note_own(plex, rk, want, key=None):
    """Right after a call of the harness's own that changed the title's watched state: write the state that call
    made into the title's watched record (`own`), the proof its undo needs. `want(state)` says whether a state read
    is what the call makes; one that never shows (20 s) is not noted, so whatever else moved the state is never
    taken for the harness's. False when nothing was noted, and for a title with no record."""
    key = key or _OWN.get(str(rk))
    if not key:
        return False
    st = _poll(lambda: (lambda s: s if s is not None and want(s) else None)(_read_state(plex, rk)), 20, gap=1)
    return bool(st) and journal_update(key, own=dict(st, play=False))


def _mark(plex, path, rk):
    """/:/scrobble or /:/unscrobble on the title, as the harness. The HTTP status. The state the call made is noted
    in the title's watched record (_note_own): a view count one above the last the harness knows as its own and no
    offset for a scrobble, nothing set for an unscrobble."""
    rec = _journal_get(_OWN.get(str(rk)))
    st = plex.call("GET", path, {"key": rk, "identifier": H.PROVIDER})[0]
    if rec and 200 <= st < 300:
        base = H._int((rec.get("own") or rec.get("snap") or {}).get("count"))
        _note_own(plex, rk, (lambda s: s["count"] == base + 1 and not s["offset"]) if path.endswith("/scrobble")
                  else (lambda s: not (s["count"] or s["offset"] or s["last"])), rec["key"])
    return st


def _unmark_own(plex, rk):
    """/:/unscrobble on a title this run marked watched itself, sent only while the title's state is still the one
    the harness noted as its own (the record's `own`): anything else is someone's change since, and an unscrobble
    would wipe it. The HTTP status, or None when nothing was sent."""
    rec = _journal_get(_OWN.get(str(rk)))
    if not rec or not _is_own(rec.get("own"), _read_state(plex, rk)):
        return None
    return _mark(plex, "/:/unscrobble", rk)


def _progress(plex, rk, ms):
    """Set the title's resume point to `ms` (/:/progress), as the harness, and note the state that made in the
    title's watched record. The HTTP status."""
    st = plex.call("GET", "/:/progress", {"key": rk, "identifier": H.PROVIDER, "time": ms, "state": "stopped"})[0]
    if 200 <= st < 300:
        _note_own(plex, rk, lambda s: s["offset"] > 0 and abs(s["offset"] - int(ms)) <= 1000)
    return st


def _listed(plex, rk, path):
    return str(rk) in ids_in_container(plex.mc(path))


def _read_state(plex, rk):
    """The watched-state facts of an item (viewCount, viewOffset, lastViewedAt), or None when it cannot be read."""
    md = _meta(plex, rk)
    if not md:
        return None
    return {"count": H._int(md.get("viewCount")), "offset": H._int(md.get("viewOffset")),
            "last": H._int(md.get("lastViewedAt"))}


def _player_holds(plex, rk):
    """Does the sandbox player hold the title `rk` now? By the server's session list, and by the player's own
    timeline: the server drops its record of a paused play after a while, and the player still holds the title."""
    s = H.my_session(plex)
    if s and s["rk"] == str(rk):
        return True
    state, key = timeline_item(_timeline_body(plex))
    return state in ("playing", "paused", "buffering") and key == str(rk)


def _others_play(plex, rk):
    """Does a player that is not the sandbox player play the title `rk` now? True, False, or None when the
    server's session list cannot be read (which is not "no")."""
    st, doc = plex.call("GET", "/status/sessions")
    mc = (doc or {}).get("MediaContainer") if st == 200 else None
    if not isinstance(mc, dict):
        return None
    return any(isinstance(m, dict) and str(m.get("ratingKey")) == str(rk)
               and (m.get("Player") or {}).get("machineIdentifier") != H.PLAYER for m in mc.get("Metadata") or [])


def _player_at(plex, rk):
    """Where the sandbox player is in the title `rk` (ms): by the server's session of it, else by the player's own
    timeline. None when the player does not hold the title or gives no position."""
    s = H.my_session(plex)
    if s and s["rk"] == str(rk):
        return s["vo"]
    body = _timeline_body(plex)
    state, key = timeline_item(body)
    return parse_timeline(body)[1] if state in ("playing", "paused", "buffering") and key == str(rk) else None


def _note_play(plex, rk, key=None):
    """Before the sandbox player is stopped on a title: write the state its play made into the title's watched
    record (`own`, marked `play` and with the time of the note, `at`: the stop's last position may move the state
    a little further, _is_own). Noted only when the state is shown to be the play's: the sandbox player holds the
    title, no other player plays it, the view count is the last one the harness knows as its own, and the offset
    is where the player is (give or take OWN_PLAY_S). The note, or None when none was made (no record, not shown,
    or a source could not be read)."""
    key = key or _OWN.get(str(rk))
    rec = _journal_get(key)
    if not rec or not _player_holds(plex, rk) or _others_play(plex, rk) is not False:
        return None
    base = H._int((rec.get("own") or rec.get("snap") or {}).get("count"))

    def shown():  # Plex writes a play's position into the state a moment after the player reports it
        now, at = _read_state(plex, rk), _player_at(plex, rk)
        if now is None or at is None or now["count"] != base or abs(now["offset"] - at) > OWN_PLAY_S * 1000:
            return None
        return now
    now = _poll(shown, 15, gap=1)
    if not now or _others_play(plex, rk) is not False:
        return None
    own = dict(now, play=True, at=time.time())
    return own if journal_update(key, own=own) else None


def _end_own_play(plex, rk, key):
    """Before a title's watched state is put back, the sandbox player must not be playing it: a play that goes on (a
    killed run leaves one, and so does a stop that did not take) keeps moving the state, so an undo under it does
    not hold. "" when no play of it is left, else why nothing may be put back.
    The stop itself changes the title: the player sends its last position and Plex writes it into the state. So
    the player is stopped only when the state is shown to be its own play's (_note_play: it is where the player is,
    and nobody else plays the title). A player that holds the title while the state is somewhere else (the account
    holder watched it since, on another device) is left as it is: stopping it would write the player's position
    over their state."""
    if not _player_holds(plex, rk):
        return ""
    if _note_play(plex, rk, key) is None:
        return (NEEDS_OWNER + "the sandbox player holds the title, but the title's watched state is not shown to be "
                "that play's (another player plays it, the state is not where the sandbox player is, or it cannot be "
                "read): the player was not stopped and nothing was put back. Stop the sandbox player by hand, and "
                "mark the title unplayed in Plex if its state is not wanted")
    H._stop_and_wait(plex)
    if _player_holds(plex, rk):
        return "the sandbox player still plays the title (the stop did not take): nothing is put back under a play"
    return ""


def _own_client(cid):
    """Is a Plex client identifier one of this harness's: the sandbox player, or a name its own calls carry?"""
    cid = str(cid or "")
    return bool(cid) and (cid == H.PLAYER or cid.startswith("e2e-"))


def _own_views(plex, rk, since, more):
    """Does the server's history give every completed view of `rk` since `since` to this harness, and are there
    at least `more` of them (the view count's rise over the snapshot)? (ok, why). The history lists finished views
    only, each with its account and its device; the device list gives a device's client identifier. Yes only when
      - both lists can be read (a list that cannot be read proves nothing);
      - at least one view since `since` came from a harness device (_own_client), and those views name one account;
      - no view of that account since `since` came from any other device, from a device the list does not name or
        that has no client identifier, or names no device at all;
      - the harness's views are at least `more`.
    Views of other accounts (a shared or managed user of the same server) do not touch this account's state and
    are not looked at."""
    st, doc = plex.call("GET", "/status/sessions/history/all", {"metadataItemID": rk, "sort": "viewedAt:desc"})
    mc = (doc or {}).get("MediaContainer") if st == 200 else None
    if not isinstance(mc, dict):
        return False, "the server's history cannot be read"
    st, doc = plex.call("GET", "/devices")
    dc = (doc or {}).get("MediaContainer") if st == 200 else None
    if not isinstance(dc, dict):
        return False, "the server's device list cannot be read"
    cids = {str(d.get("id")): d.get("clientIdentifier") for d in dc.get("Device") or [] if isinstance(d, dict)}
    views = [m for m in mc.get("Metadata") or [] if isinstance(m, dict) and str(m.get("ratingKey")) == str(rk)
             and H._int(m.get("viewedAt")) >= since]

    def ours(m):
        return m.get("deviceID") is not None and _own_client(cids.get(str(m.get("deviceID"))))
    accounts = {str(m.get("accountID")) for m in views if ours(m) and m.get("accountID") is not None}
    mine = [m for m in views if ours(m)]
    if not mine:
        return False, "the server's history lists no completed view of the title from a harness device"
    if len(accounts) != 1 or any(m.get("accountID") is None for m in mine):
        return False, "the harness's views in the server's history do not name one account"
    if any(not ours(m) and (m.get("accountID") is None or str(m.get("accountID")) in accounts) for m in views):
        return False, "the server's history lists a completed view of the title that is not from a harness device"
    if len(mine) < more:
        return False, "the view count rose by more than the harness's own views in the server's history"
    return True, ""


def _is_own(own, now):
    """Is the state `now` one the harness noted as its own (`own`, from _note_own or _note_play)? The very state
    noted; or, for a note made just before a stop of the harness's own play, that state as the stop's last
    position leaves it: the same view count, an offset no more than OWN_PLAY_S further on, and a lastViewedAt that
    is the noted one moved on by no more than OWN_PLAY_S, or (a play that was paused for long gets its time from
    the stop) the time of the note itself, give or take the clock difference to the server."""
    if not isinstance(own, dict) or not own or not now:
        return False
    if not state_diff(own, now):
        return True
    if not own.get("play") or now["count"] != H._int(own.get("count")):
        return False
    if not 0 <= now["offset"] - H._int(own.get("offset")) <= OWN_PLAY_S * 1000:
        return False
    if 0 <= now["last"] - H._int(own.get("last")) <= OWN_PLAY_S:
        return True
    at = own.get("at")
    return isinstance(at, (int, float)) and -WINDOW_SLACK_S <= now["last"] - at <= OWN_PLAY_S + WINDOW_SLACK_S


def _own_change(plex, rk, snap, now, rec):
    """Is a watched state `now` that differs from the snapshot shown to be this harness's own change? (ok, why).
      - yes when it is the state the harness noted in the record `rec` right after its own call, or the state of
        its own play around the stop (_is_own);
      - yes when it is a finished view (the count rose, no offset) and the server's history gives every view of
        the title since the record was written to a harness device (_own_views): a play the kill left running
        went on to the title's end.
    Nothing else is proof: not the time of the change, and not a state that only could be the harness's."""
    if not isinstance(rec, dict):
        return False, "the undo record cannot be read"
    if _is_own(rec.get("own"), now):
        return True, ""
    if now["count"] > snap["count"] and not now["offset"]:
        if not rec.get("ts"):
            return False, "the undo record does not say when it was written"
        return _own_views(plex, rk, float(rec["ts"]) - WINDOW_SLACK_S, now["count"] - snap["count"])
    return False, "the state is not one this harness noted as its own change"


def _restore_state(plex, rk, snap, key=None):
    """Put the item's watched state back to `snap` (from _read_state) and read it back. (ok, why): every call's
    HTTP status is checked, and the item must then equal the snapshot in viewCount, viewOffset and lastViewedAt
    (Plex has no call that sets lastViewedAt: a title watched before may differ there, and that is a FAIL).
    A play of the title on the sandbox player is ended first (_end_own_play); while one goes on nothing is put back
    and the caller keeps the undo. A state that differs is put back only on proof that the change is this
    harness's (_own_change, from the pending-undo record `key`), the same in a run and in a replay. Without it
    nothing is sent and the reason starts with NEEDS_OWNER: the caller keeps the record and says FAIL. Run again on
    a state already put back, it sends nothing."""
    if not snap:
        return False, "no snapshot was taken"
    why = _end_own_play(plex, rk, key)
    if why:
        return False, why
    now = _read_state(plex, rk)
    if now is None:
        return False, "the watched state cannot be read"
    if not state_diff(snap, now):
        return True, ""
    if snap["count"] or snap["offset"] or snap["last"]:
        # Plex cannot set lastViewedAt and each scrobble lands in the plex.tv-synced history: a title that was
        # watched or in progress is never scrobbled to be put back (the scenarios refuse such titles first)
        return False, "the title was watched or in progress when found: it is not scrobbled to put that back"
    ok, why = _own_change(plex, rk, snap, now, _journal_get(key))
    if not ok:
        return False, (f"{NEEDS_OWNER}the title's watched state differs from what was found and the change is not "
                       f"shown to be this harness's ({why}): nothing was sent. Mark the title unplayed in Plex if the "
                       f"change is not wanted, then drop the record with discard-undo {key or ''}".rstrip())
    bad = []

    def sent(st):
        if not 200 <= st < 300:
            bad.append(st)
        return 200 <= st < 300

    sent(_mark(plex, "/:/unscrobble", rk))
    _poll(lambda: not state_diff(snap, _read_state(plex, rk)), 15, gap=2)
    diff = state_diff(snap, _read_state(plex, rk))
    if bad or diff:
        return False, ("HTTP " + ", ".join(str(x) for x in bad) if bad else "") + \
            (("; " if bad else "") + "differs: " + ", ".join(diff) if diff else "")
    return True, ""


def _restore_report(scn, plex, label, rk, snap, key):
    """Restore the state and say so; a state that could not be put back exactly is a FAIL, and so is a difference
    that is not shown to be this run's (see _restore_state): it is left as it is, with its record `key`, for the
    owner. True when the undo is done with."""
    ok, why = _restore_state(plex, rk, snap, key)
    if ok:
        H.say("INFO", scn, f"the {label} title's watched state is as found")
    else:
        H.say("FAIL", scn, f"the {label} title's watched state was NOT put back exactly ({why})")
    return ok


def _report_change(scn, plex, label, rk, snap):
    """A read-only scenario's look at the watched state after it ran: a difference is an INFO and is never put
    back (the scenario changed nothing; whatever changed it is not the harness's to undo)."""
    diff = state_diff(snap, _read_state(plex, rk))
    if diff:
        H.say("INFO", scn, f"the {label} title's watched state changed during this read-only run ({', '.join(diff)}): "
              "it is left as it is")


def _guarded(plex, scn, t, fn, need_stop, strict=True):
    """`fn()` on the title `t` with its watched state snapshotted before and restored (and read back) after,
    whatever `fn` did (a play leaves a viewOffset and a Continue Watching entry). None, with a FAIL or SKIP line,
    when the state cannot be read first, or (`strict`, a scenario that changes watched state) when the title is
    already watched or in progress or the undo cannot be recorded. The undo is on disk while `fn` runs, so a run
    that is killed leaves it for the next one. While `fn` runs the title is in _OWN, so each change the harness
    makes to its state is noted in the record (_mark, _progress, _stop): only a change shown to be the harness's
    own is undone (_restore_state), here and in the replay. The record goes only when the state was read back.
    Without `strict` (a read-only scenario) nothing is put back: a change is reported. Each cleanup step has its
    own try."""
    snap = _read_state(plex, t.rk)
    if snap is None:
        H.say("FAIL", scn, f"the {t.label} title's watched state cannot be read: nothing was run on it")
        return None
    key = None
    if strict:
        if snap["count"] or snap["offset"] or snap["last"]:
            H.say("SKIP", scn, f"the {t.label} title is already watched or in progress: it is never touched")
            return None
        key = journal_add({"type": "watched", "rk": t.rk, "snap": snap})
        if key is None:
            H.say("SKIP", scn, "the pending-undo record cannot be written: nothing was run")
            return None
        _OWN[str(t.rk)] = key
    try:
        return fn()
    finally:
        cl = _Cleanup()
        if need_stop:
            cl.run(lambda: _stop(plex), lambda e: H.say("INFO", scn, f"the stop of the play failed ({type(e).__name__})"))
        if strict:
            ok = cl.run(lambda: _restore_report(scn, plex, t.label, t.rk, snap, key),
                        lambda e: H.say("FAIL", scn, f"the {t.label} title's watched state was NOT put back "
                                        f"({type(e).__name__})"))
            if ok:
                cl.run(lambda: journal_clear(key))
            _OWN.pop(str(t.rk), None)
        else:
            cl.run(lambda: _report_change(scn, plex, t.label, t.rk, snap))
        cl.done()


def _watched(plex, t, cfg):
    scn, out, rk = cfg["scn"], {}, t.rk
    try:
        if not _begin(scn, plex, t):
            return {"play": Outcome(False, note="no session")}
        if not H.wait_advancing(plex, rk, _w(cfg)):
            return {"play": Outcome(False, note="the play never advanced")}
        time.sleep(15)
        last = H.my_session(plex)
        _stop(plex)
        vo = _state(plex, rk)[1]
        near = last is not None and abs(vo - last["vo"]) <= cfg["tol_ms"] + 15_000
        out["view offset"] = Outcome(vo > 0 and near, f"{vo // 1000}s", f"last seen {(last or {}).get('vo', 0) // 1000}s")
        for name, path in (("continue watching", "/hubs/continueWatching"), ("on deck", "/library/onDeck")):
            out[name] = Outcome(bool(_poll(lambda p=path: _listed(plex, rk, p), 30)), note="listed after the stop")
        _mark(plex, "/:/scrobble", rk)
        c, o = _poll(lambda: (lambda s: s if s[0] >= 1 else None)(_state(plex, rk)), 20) or _state(plex, rk)
        out["mark watched"] = Outcome(c >= 1 and o == 0, f"count {c}, offset {o}")
        gone = _poll(lambda: not _listed(plex, rk, "/library/onDeck") and not _listed(plex, rk, "/hubs/continueWatching"), 30)
        out["watched leaves deck"] = Outcome(bool(gone), note="not on deck or in continue watching")
        sent = _unmark_own(plex, rk)
        c = sent is not None and _poll(lambda: _state(plex, rk)[0] == 0, 20)
        out["mark unwatched"] = Outcome(bool(c), note="view count back to 0" if sent is not None else
                                        "not sent: the title's state is not the one this run's own scrobble made")
    finally:  # _guarded puts the state found at the start back, and reads it back
        _stop(plex)
    return out


def sc_parity_watched(kind="movie"):
    """Watched state and On Deck, offloaded row against the control. Changes the watched state of both titles
    for the token's account; the state found is put back."""
    _run_pair(_name("parity-watched", kind), _watched, kind=kind)


# -- parity-audio

def _audio(plex, t, cfg):
    scn, rk = cfg["scn"], t.rk
    pid, audio, _ = H._streams(plex, rk)
    if len(audio) < 2:
        H.say("SKIP", scn, f"the {t.label} title has {len(audio)} audio track(s); a title with two or more is needed")
        return None
    a0 = H._selected(audio)
    other = next(str(x.get("id")) for x in audio if str(x.get("id")) != a0)
    out = {}
    key = journal_add({"type": "selection", "rk": rk, "pid": pid, "audio": a0, "set": [other]}) if pid else None
    if key is None:
        H.say("SKIP", scn, "the selection cannot be put back after a kill (no part id, or the pending-undo record "
              "cannot be written): nothing was changed")
        return None
    try:
        if not _begin(scn, plex, t):
            return {"play": Outcome(False, note="no session")}
        before = H.my_session(plex)
        t_cmd = time.time()
        ref_vo, ref_t = (before["vo"] if before else None), t_cmd  # where the play must be, and since when
        st = H.player_cmd(plex, "/player/playback/setStreams", {"audioStreamID": other, "type": "video"})
        out["accepted"] = Outcome(st == 200, f"HTTP {st}")
        how = "from the player's command"
        now = _poll(lambda: H._selected(H._streams(plex, rk)[1]) == other, 15)
        if not now and pid:  # the part update a Plex client sends next to the command
            plex.call("PUT", f"/library/parts/{pid}", {"audioStreamID": other, "allParts": 1})
            how = "after the part update"
            now = _poll(lambda: H._selected(H._streams(plex, rk)[1]) == other, 15)
        out["server shows new track"] = Outcome(bool(now), how if now else "")
        ses = _poll(lambda: session_stream_id(_session_md(plex), 2) == other, 30)
        if now and how != "from the player's command" and not ses:
            # A player that does not act on setStreams (the sandbox's MPV shim) is switched the way a Plex client
            # switches a direct play: the play is started again where it was, and the new play takes the part's
            # selection. That play has to start, list the new audio stream and keep going on this file, so the
            # check is the same on the offloaded row (a start in the middle) as on the control.
            # A session without a position reads as 0: a restart there would play the file's head, not where it was
            # (on the offloaded row, not the remote middle), so that is a SKIP, as is a session of another title.
            cur = H.my_session(plex)
            off = cur["vo"] if cur and cur.get("rk") == str(rk) else 0
            if not off or off <= 0:
                H.say("SKIP", scn, "audio switch: the player did not act on the command and its position cannot be "
                      "read, so the play cannot be started again where it was")
                return None
            ref_vo, ref_t = off, time.time()
            out["play restarted on the new track"] = Outcome(_begin(scn, plex, t, offset_ms=off),
                                                             f"at {off // 1000}s")
            ses = _poll(lambda: session_stream_id(_session_md(plex), 2) == other, 30)
        out["session lists the new track"] = Outcome(bool(ses), note="the server's session for the play lists the new "
                                                     "audio stream (on a direct play the player decodes it)")
        w = H.wait_advancing(plex, rk, _w(cfg))
        out["play goes on"] = Outcome(w is not None, f"{int(w)}s" if w is not None else "")
        after = H.my_session(plex)
        if ref_vo is not None and after:
            ok, err = within_tolerance(ref_vo, after["vo"], (time.time() - ref_t) * 1000, cfg["tol_ms"])
            out["position kept"] = Outcome(ok, f"error {err // 1000}s")
    finally:
        cl = _Cleanup()
        cl.run(lambda: _stop(plex))
        # a0 "0" is none selected: put back as well
        ok, why = cl.run(lambda: _put_selection(plex, pid, rk, "audio", a0, [other]),
                         lambda e: (False, type(e).__name__)) or (False, "interrupted")
        out["cleanup"] = Outcome(ok, "audio selection back" if ok else why, "status checked, read back")
        if not ok:
            H.say("FAIL", scn, f"the {t.label} title's audio selection was NOT put back ({why})")
        else:
            cl.run(lambda: journal_clear(key))
        cl.done()
    return out


def sc_parity_audio(kind="movie"):
    """Audio track switch on a multi-audio title, against the control. The selection found is put back."""
    _run_pair(_name("parity-audio", kind), _audio, kind=kind, optional=("session lists the new track",))


# -- parity-subtitle

def _ext_subs(plex, rk):
    pid, _, subs = H._streams(plex, rk)
    return pid, [x for x in subs if x.get("index") is None and x.get("key")]


def _play_with_sub(scn, plex, t, sid, cfg):
    if not _begin(scn, plex, t):
        return Outcome(False, note="no session")
    st = H.player_cmd(plex, "/player/playback/setStreams", {"subtitleStreamID": sid, "type": "video"})
    return Outcome(H.wait_advancing(plex, t.rk, _w(cfg)) is not None, f"setStreams HTTP {st}")


def _subtitle_existing(plex, t, cfg, pid, sub, s0):
    """An external subtitle already beside the title: select it, fetch it, play with it. Writes no file."""
    scn, rk, sid = cfg["scn"], t.rk, str(sub.get("id"))
    out = {"external subtitle listed": Outcome(True, "already there", f"codec {sub.get('codec') or '?'}")}
    key = journal_add({"type": "selection", "rk": rk, "pid": pid, "subtitle": s0, "set": [sid]})
    if key is None:
        H.say("SKIP", scn, "the pending-undo record cannot be written: the selection was not changed")
        return None
    try:
        st = plex.call("PUT", f"/library/parts/{pid}", {"subtitleStreamID": sid, "allParts": 1})[0]
        out["part PUT"] = Outcome(st == 200, f"HTTP {st}")
        out["selected"] = Outcome(bool(_poll(lambda: H._selected(H._streams(plex, rk)[2]) == sid, 20)))
        code, body = plex.raw(sub["key"], limit=4 << 20)
        out["renders"] = Outcome(code == 200 and looks_like_subtitle(body, sub.get("codec")),
                                 f"HTTP {code}, {len(body)} bytes")
        out["play goes on with it"] = _play_with_sub(scn, plex, t, sid, cfg)
    finally:
        cl = _Cleanup()
        cl.run(lambda: _stop(plex))
        # status checked, read back ("0" is none)
        ok, why = cl.run(lambda: _put_selection(plex, pid, rk, "subtitle", s0, [sid]),
                         lambda e: (False, type(e).__name__)) or (False, "interrupted")
        out["cleanup"] = Outcome(ok, "selection back" if ok else why, "the selection found is back")
        if ok:
            cl.run(lambda: journal_clear(key))
        else:
            H.say("FAIL", scn, f"the {t.label} title's subtitle selection was NOT put back ({why})")
        cl.done()
    return out


def _subtitle(plex, t, cfg):
    scn, rk = cfg["scn"], t.rk
    pid, ext0 = _ext_subs(plex, rk)
    _, _, subs = H._streams(plex, rk)
    s0 = H._selected(subs)
    if ext0 and pid:
        return _subtitle_existing(plex, t, cfg, pid, ext0[0], s0)
    media = _disk_file(plex, t)
    if not media:
        H.say("SKIP", scn, f"the {t.label} title has no external subtitle and its library path is not visible on this host")
        return None
    srt = sidecar_path(media)
    if os.path.lexists(srt):
        H.say("SKIP", scn, f"a file already sits at the {t.label} title's subtitle path and Plex does not list it; "
              "nothing is overwritten")
        return None
    if not _tierfs_ok(scn, "the scan that makes Plex list the written subtitle (nothing was written)"):
        return None
    known = {str(x.get("id")) for x in ext0}
    md0 = _meta(plex, rk)
    dur, sec = H._int(md0.get("duration")), md0.get("librarySectionID")
    tmp = os.path.join(os.path.dirname(srt), SRT_TMP.format(uuid.uuid4().hex[:12]))
    rec = {"type": "srt", "path": srt, "tmp": tmp, "ino": None, "rk": rk, "sec": sec,
           "folder": os.path.dirname(srt), "known": sorted(known)}
    ksel = journal_add({"type": "selection", "rk": rk, "pid": pid, "subtitle": s0})
    ksrt = journal_add(rec)
    if ksel is None or ksrt is None:
        journal_clear(ksel)
        journal_clear(ksrt)
        H.say("SKIP", scn, "the pending-undo record cannot be written: nothing was written")
        return None
    out, chose = {}, []
    try:
        _write_srt(rec, make_srt(dur or 7_200_000), ksrt)
        _plex_refresh(plex, sec, os.path.dirname(srt), rk)
        new = _poll(lambda: [x for x in _ext_subs(plex, rk)[1] if str(x.get("id")) not in known], 90)
        out["external subtitle listed"] = Outcome(bool(new), "added", "new external stream listed after the refresh")
        if not new:
            return out
        if len(new) > 1:  # another subtitle came at the same time: which stream is the written file's is not known
            out["external subtitle listed"] = Outcome(False, f"{len(new)} new streams", "one new stream is expected")
            return out
        sid = str(new[0].get("id"))
        # the stream is named in both records before it is chosen: the undo of the file waits for this stream to
        # go (and for no other), and the undo of the selection is sent only over this choice
        if not journal_update(ksrt, sid=sid) or not journal_update(ksel, set=[sid]):
            out["part PUT"] = Outcome(False, note="the pending-undo record could not be written: nothing was chosen")
            return out
        rec["sid"] = sid
        chose.append(sid)
        st = plex.call("PUT", f"/library/parts/{pid}", {"subtitleStreamID": sid, "allParts": 1})[0]
        out["part PUT"] = Outcome(st == 200, f"HTTP {st}")
        sel = _poll(lambda: H._selected(H._streams(plex, rk)[2]) == sid, 20)
        out["selected"] = Outcome(bool(sel))
        code, body = plex.raw(new[0]["key"], limit=4 << 20)
        out["renders"] = Outcome(code == 200 and MARKER.encode() in body, f"HTTP {code}, {len(body)} bytes")
        out["play goes on with it"] = _play_with_sub(scn, plex, t, sid, cfg)
    finally:
        cl = _Cleanup()
        cl.run(lambda: _stop(plex))
        ok, why = cl.run(lambda: _put_selection(plex, pid, rk, "subtitle", s0, chose),
                         lambda e: (False, type(e).__name__)) or (False, "interrupted")
        if ok:
            cl.run(lambda: journal_clear(ksel))
        else:
            H.say("FAIL", scn, f"the {t.label} title's subtitle selection was NOT put back ({why})")
        out["cleanup"] = cl.run(lambda: _drop_written_srt(scn, plex, rec, ksrt),
                                lambda e: Outcome(False, type(e).__name__, "the written subtitle file was NOT removed"))
        cl.done()
    return out


def _drop_written_srt(scn, plex, rec, ksrt):
    """The scenario's own cleanup of the subtitle it wrote: the undo of its pending-undo record (`rec`, as it is on
    disk under `ksrt`) by the routine the replay runs (_undo_srt). The record goes only once the file is gone, Plex
    has scanned and no longer lists the stream. While tierfs is not healthy nothing is removed and the record
    stays for the next run. The cleanup Outcome."""
    if not H.tierfs_healthy():
        H.say("INFO", scn, "tierfs is not healthy: the written subtitle file stays, with its pending-undo record, "
              "until a run can remove it and scan")
        return Outcome(False, "left for the next run", "tierfs is not healthy: no scan may run, so the file stays")
    ok, why = _undo_srt(plex, rec)
    if not ok:
        return Outcome(False, "left for the next run", why)
    journal_clear(ksrt)
    return Outcome(True, note="file deleted, stream gone after the scan")


def sc_parity_subtitle(kind="movie"):
    """An external subtitle, offloaded row against the control. One already beside the title is used as it is
    (no file written; the selection found is put back). Else one small .srt this scenario creates is placed
    beside the library link after the offload and removed at the end (never an existing file)."""
    _run_pair(_name("parity-subtitle", kind), _subtitle, kind=kind)


# -- parity-seek

def _seek_point(plex, rk, target, wait_s):
    """Seek, wait for the play to go on near the target, pause, read the position. (reported, play ms) or None."""
    H.player_cmd(plex, "/player/playback/seekTo", {"offset": int(target), "type": "video"})
    end, prev, t_ok = time.time() + wait_s, None, None
    while time.time() < end:
        time.sleep(2)
        s = H.my_session(plex)
        if s and s["rk"] == str(rk) and s["state"] == "playing" and prev is not None and s["vo"] > prev \
                and abs(s["vo"] - target) <= 30_000:
            t_ok = time.time()
            break
        prev = s["vo"] if s and s["rk"] == str(rk) else prev
    H.player_cmd(plex, "/player/playback/pause", {"type": "video"})
    t_pause = time.time()
    time.sleep(4)
    s = H.my_session(plex)
    if not s or s["rk"] != str(rk):
        return None
    play_ms = ((t_pause - t_ok) * 1000 + 2000) if t_ok else 2000
    H.player_cmd(plex, "/player/playback/play", {"type": "video"})
    time.sleep(2)
    return s["vo"], play_ms


def _seek(plex, t, cfg):
    scn, rk = cfg["scn"], t.rk
    dur = H._int(_meta(plex, rk).get("duration"))
    if dur < 600_000:
        H.say("SKIP", scn, f"the {t.label} title is shorter than 10 minutes")
        return None
    out = {}
    if not _begin(scn, plex, t):
        return {"play": Outcome(False, note="no session")}
    for i, f in enumerate(cfg["points"], 1):
        target = int(dur * f)
        got = _seek_point(plex, rk, target, _w(cfg))
        if got is None:
            out[f"point {i} ({int(f * 100)}%)"] = Outcome(False, note="session lost")
            break
        ok, err = within_tolerance(target, got[0], got[1], cfg["tol_ms"])
        out[f"point {i} ({int(f * 100)}%)"] = Outcome(ok, f"off by {err // 1000}s", f"target {target // 1000}s, "
                                                      f"reported {got[0] // 1000}s")
    return out


def sc_parity_seek(kind="movie"):
    """Target against reported position at each point, within E2E_SEEK_TOL_MS, offloaded row against the control."""
    _run_pair(_name("parity-seek", kind), _seek, kind=kind)


# -- parity-directplay

def _directplay(plex, t, cfg):
    scn, rk = cfg["scn"], t.rk
    t0 = time.time()
    if not _begin(scn, plex, t):
        return {"starts": Outcome(False, note="no session")}
    w = H.wait_advancing(plex, rk, _w(cfg, 120))
    secs = round(time.time() - t0)
    out = {"starts": Outcome(w is not None, f"{secs} s", "from playMedia to a moving picture", n=secs)}
    if w is None:
        return out
    dec = stream_decision(_session_md(plex))
    out["direct play"] = Outcome(dec == "directplay", dec)
    lib = {H._int(p.get("size")) for m in _meta(plex, rk).get("Media") or [] for p in m.get("Part") or []}
    sizes = set((H.my_session(plex) or {}).get("sizes") or [])
    want = H._int(t.row["size"]) if t.row else 0
    ok = bool(sizes) and sizes <= lib and (not want or want in sizes)
    out["session reads the library file"] = Outcome(ok, f"{len(sizes)} part(s)", "the size of the library part")
    st = advance_stats(_sample(plex, rk, _w(cfg, 300), done=lambda s: advance_stats(s)["film_s"] >= 120))
    out["plays 120 s of film"] = Outcome(st["film_s"] >= 115, f"{int(st['film_s'])} s in {int(st['wall_s'])} s")
    out["longest stall"] = Outcome(st["stall_s"] <= 30, f"{int(st['stall_s'])} s", n=st["stall_s"])
    return out


def sc_parity_directplay(kind="movie"):
    """Direct play, offloaded row (started 90 s before the end of its local head, so the play crosses into bytes
    that are not local) against the control: the start, the decision, the file the session reads, 120 s of film
    and the longest stall. The offloaded row is fetched whole by the play."""
    _run_pair(_name("parity-directplay", kind), _directplay, kind=kind, remote=True,
              worse={"starts": worse_by(15), "longest stall": worse_by(15)})


# -- parity-transcode

def _transcode(plex, t, cfg):
    rk, kbps, sh = t.rk, cfg["transcode_kbps"], cfg["shared"]
    dur = H._int(_meta(plex, rk).get("duration"))
    if not dur:
        return {"started": Outcome(False, note="no duration in Plex")}
    if "frac" not in sh:  # the offload side picks the start, the control uses the same fraction
        row = t.row or {}
        size = H._int(row.get("size")) or 1
        sh["frac"] = min(0.9, (H._int(row.get("head_len")) + 96 * H.MIB) / size) if row.get("state") != "whole" else 0.3
    r = _hls_pull(plex, rk, dur * sh["frac"] / 1000, kbps, _w(cfg))
    out = {"started": Outcome(r["started"], f"HTTP {r['status']}", f"at {int(sh['frac'] * 100)} % of the title")}
    got = [b for _, b in r["segs"] if b]
    out["3 segments"] = Outcome(len(got) >= 3, f"{len(got)} from segment {r['start_seg']}, first after {r['first']} s",
                                n=r["first"])
    out["video re-encoded"] = Outcome(r["decision"] == "transcode", r["decision"] or "not listed")
    durs = [d for d, b in r["segs"] if b and d]
    if got and len(durs) == len(got):
        kb = seg_kbps(sum(got), sum(durs))
        out["bitrate"] = Outcome(TRANSCODE_MIN_KBPS <= kb <= 1.5 * kbps + 384, f"{int(kb)} kbps",
                                 f"asked {kbps} kbps of video, at least {TRANSCODE_MIN_KBPS} counts as video")
    else:
        out["bitrate"] = Outcome(True, NOT_COMPARED, "no segment durations")
    return out


def sc_parity_transcode(kind="movie"):
    """A server transcode (Plex Web's requests) at E2E_TRANSCODE_KBPS, starting past the offloaded row's local
    head, against the control at the same point. The offloaded row is fetched whole by the transcode."""
    _run_pair(_name("parity-transcode", kind), _transcode, need_player=False, kind=kind, remote=True,
              worse={"3 segments": worse_by(15)}, optional=("video re-encoded",))


# -- parity-resume

def _resume(plex, t, cfg):
    scn, rk, sh = cfg["scn"], t.rk, cfg["shared"]
    dur = H._int(_meta(plex, rk).get("duration"))
    if not dur:
        return {"progress stored": Outcome(False, note="no duration in Plex")}
    if "frac" not in sh:
        row = t.row or {}
        size = H._int(row.get("size")) or 1
        sh["frac"] = min(0.9, max(0.4, H._int(row.get("head_len")) / size + 0.05))
    target = int(dur * sh["frac"])
    out = {}
    try:
        st = _progress(plex, rk, target)
        stored = _poll(lambda: abs(_state(plex, rk)[1] - target) <= 1000, 20)
        vo = _state(plex, rk)[1]
        out["progress stored"] = Outcome(bool(stored), f"HTTP {st}", f"resume point {vo // 1000}s")
        t1 = time.time()
        if not _begin(scn, plex, t, offset_ms=vo or target):
            out["resumes"] = Outcome(False, note="no session")
            return out
        w = H.wait_advancing(plex, rk, _w(cfg), near_ms=vo or target)
        secs = round(time.time() - t1)
        out["resumes"] = Outcome(w is not None, f"{secs} s", "from playMedia to a moving picture", n=secs)
        s = H.my_session(plex)
        if s and s["rk"] == str(rk):
            ok, err = within_tolerance(vo or target, s["vo"], (time.time() - t1) * 1000, cfg["tol_ms"])
            out["at the stored position"] = Outcome(ok, f"off by {err // 1000}s")
        else:
            out["at the stored position"] = Outcome(False, note="no session")
    finally:
        _stop(plex)
    return out


def sc_parity_resume(kind="movie"):
    """Resume from a stored point past the offloaded row's local head (as a client resumes from Continue
    Watching), against the control at the same fraction. The watched state found is put back. The offloaded
    row is fetched whole by the play."""
    _run_pair(_name("parity-resume", kind), _resume, kind=kind, remote=True, worse={"resumes": worse_by(15)})


# -- parity-two-streams

def _two_streams(plex, t, cfg):
    scn, rk = cfg["scn"], t.rk
    md = _meta(plex, rk)
    part = H._part(md, H._int(t.row["size"])) if t.row else H._part(md)
    if not part or not part.get("key"):
        return {"player goes on": Outcome(False, note="no part of the row's size in Plex")}
    size = H._int(part.get("size"))
    head = H._int((t.row or {}).get("head_len"))
    length = max(H.MIB, min(H._int(os.environ.get("E2E_SECOND_MB"), 64) * H.MIB, size // 4))
    start = max(0, min(max(int(size * 0.4), head) // H.MIB * H.MIB, size - length))
    if not _begin(scn, plex, t, offset_ms=60_000):
        return {"player goes on": Outcome(False, note="no session")}
    if H.wait_advancing(plex, rk, _w(cfg, 120)) is None:
        return {"player goes on": Outcome(False, note="the play never advanced")}
    res = {}
    th = threading.Thread(target=H._range_read, args=(plex, part["key"], start, length, res,
                                                      H.client_id("parity-second")), daemon=True)
    th.start()
    samples = _sample(plex, rk, _w(cfg, 300), done=lambda s: not th.is_alive() and s[-1][0] - s[0][0] >= 45)
    th.join(5)
    st = advance_stats(samples)
    ok, why = judge_advance(st)
    out = {"player goes on": Outcome(ok, f"{int(st['film_s'])} s of film in {int(st['wall_s'])} s",
                                     "; ".join(why) or f"longest stall {int(st['stall_s'])} s, {len(samples)} samples")}
    got = res.get("status") in (200, 206) and res.get("n") == length and not res.get("error")
    out["second stream gets its bytes"] = Outcome(got, f"{res.get('n', 0) // H.MIB} of {length // H.MIB} MiB in "
                                                  f"{res.get('secs')} s", f"HTTP {res.get('status')}, error "
                                                  f"{res.get('error') or 'none'}")
    out["no zero-filled block"] = Outcome(res.get("zero", 0) == 0, f"{res.get('zero', 0)} zero MiB")
    ref = None
    if t.row is not None:  # the offloaded file can be compared once the play's fetch made it whole
        _stop(plex)
        id = t.row["id"]
        if _poll(lambda: (H.row_of(id) or {}).get("state") == "whole", min(240, _w(cfg)), gap=10):
            ref = H._local_sha(H.row_of(id), start, length)
    else:
        ref = _local_range_sha(_disk_file(plex, t), start, length)
    out["bytes equal the local file"] = (Outcome(True, NOT_COMPARED, "no local copy to compare yet") if ref is None
                                         else Outcome(ref == res.get("sha"), "equal" if ref == res.get("sha") else "differ"))
    H.detail(f"{scn}: {t.label} rk={rk} offset={start} length={length}")
    return out


def sc_parity_two_streams(kind="movie"):
    """Two streams at once: the player plays (from a minute in) while a second client reads 64 MiB at 40 % of
    the same file through the server. The player is sampled every 3 s for the whole read and after it (no
    stall, no jump back, film keeps pace). The offloaded row is fetched whole by the second stream's read."""
    _run_pair(_name("parity-two-streams", kind), _two_streams, kind=kind, remote=True)


# -- parity-first-frame

def _time_to_frame(plex, rk, off_ms, timeout):
    """(seconds from playMedia until the position moves 1 s past where it first shows playing near `off_ms`,
    where the position was read) or (None, why)."""
    t0 = time.time()
    st, _, _ = H.play(plex, rk, off_ms, H.server_url())
    if st != 200:
        return None, f"playMedia HTTP {st}"
    first = None
    while time.time() - t0 < timeout:
        state, ms = _timeline(plex)
        src = "player timeline"
        if ms is None:
            s = H.my_session(plex)
            state, ms = (s["state"], s["vo"]) if s and s["rk"] == str(rk) else ("", None)
            src = "server session"
        if state == "playing" and ms is not None and abs(ms - off_ms) <= 120_000:
            if first is None:
                first = ms
            elif ms >= first + 1000:
                return round(time.time() - t0, 1), src
        time.sleep(0.5)
    return None, f"the position never moved in {int(timeout)} s"


def _first_frame(plex, t, cfg):
    scn, rk, sh, lim = cfg["scn"], t.rk, cfg["shared"], cfg["first_frame_s"]
    dur = H._int(_meta(plex, rk).get("duration"))
    if not dur:
        return {"cold middle start": Outcome(False, note="no duration in Plex")}
    if "mid" not in sh:
        row = t.row or {}
        size = H._int(row.get("size"))
        if row.get("state") != "whole" and size:
            head, tail = H._int(row.get("head_len")), H._int(row.get("tail_len"))
            if size - tail - head < 64 * H.MIB:
                H.say("SKIP", scn, "the try row has no remote middle (its local head and tail hold nearly all of it)")
                return None
            sh["mid"] = (head + (size - tail)) / 2 / size
        else:
            sh["mid"] = 0.5
    if H.my_session(plex):
        _stop(plex)
    out = {}
    for name, off in (("cold middle start", int(dur * sh["mid"])), ("head start", 60_000)):
        secs, src = _time_to_frame(plex, rk, off, _w(cfg, 300))
        out[name] = Outcome(secs is not None and secs <= lim, f"{secs} s" if secs is not None else src,
                            f"limit {lim} s, read from the {src}" if secs is not None else f"limit {lim} s", n=secs)
        _stop(plex)
    return out


def sc_parity_first_frame(kind="movie"):
    """Seconds from playMedia to a moving picture: a cold start in the middle of the offloaded row (bytes on the
    remote only) and a start in its head, each within E2E_FIRST_FRAME_S, against the control at the same points.
    The measured seconds are in the lines. The offloaded row is fetched whole by the middle start."""
    _run_pair(_name("parity-first-frame", kind), _first_frame, kind=kind, remote=True)


# -- parity-ondeck

def _ondeck(plex, t, cfg):
    rk = t.rk
    md = _meta(plex, rk)
    dur = H._int(md.get("duration"))
    if not dur:
        return {"view offset": Outcome(False, note="no duration in Plex")}
    out = {}
    try:
        at = int(dur * 0.3)
        _progress(plex, rk, at)
        vo = (_poll(lambda: (lambda s: s if s[1] > 0 else None)(_state(plex, rk)), 20) or _state(plex, rk))[1]
        ok, _ = within_tolerance(at, vo, 0, cfg["tol_ms"])
        out["view offset"] = Outcome(ok, f"{vo // 1000}s", f"set {at // 1000}s")
        out["on deck"] = Outcome(bool(_poll(lambda: _listed(plex, rk, "/library/onDeck"), 30)))
        out["continue watching"] = Outcome(bool(_poll(lambda: _listed(plex, rk, "/hubs/continueWatching"), 30)))
        sec = md.get("librarySectionID")
        out["section on deck"] = Outcome(bool(sec) and bool(_poll(
            lambda: _listed(plex, rk, f"/library/sections/{sec}/onDeck"), 30)))
        if cfg["kind"] == "episode":
            gp = md.get("grandparentRatingKey")
            nxt = next_leaf(plex.mc(f"/library/metadata/{gp}/allLeaves").get("Metadata") or [], rk) if gp else None
            if not nxt:
                out["next episode on deck"] = Outcome(True, NOT_COMPARED, "no next episode")
            elif H._int(nxt.get("viewCount")):
                out["next episode on deck"] = Outcome(True, NOT_COMPARED, "the next episode is already watched")
            else:
                _mark(plex, "/:/scrobble", rk)
                nk = str(nxt.get("ratingKey"))
                ok = _poll(lambda: _listed(plex, nk, "/library/onDeck") or _listed(plex, nk, "/hubs/continueWatching"), 45)
                out["next episode on deck"] = Outcome(bool(ok), note="after this one is marked watched")
    finally:
        _stop(plex)  # _guarded puts the state found at the start back, and reads it back
    return out


def sc_parity_ondeck(kind="movie"):
    """On Deck and Continue Watching from a stored progress, offloaded row against the control (no play, no
    fetch). The watched state found is put back."""
    _run_pair(_name("parity-ondeck", kind), _ondeck, need_player=False, kind=kind)


# -- parity-scan-intact

def _scan_intact(plex, t, cfg):
    rk = t.rk
    md = _meta(plex, rk)
    part = H._part(md, H._int(t.row["size"])) if t.row else H._part(md)
    sec, folder = md.get("librarySectionID"), os.path.dirname((part or {}).get("file") or "")
    if not sec or not folder:
        return {"scan asked": Outcome(False, note="no section or folder in Plex")}
    f0, items0 = H._plex_facts(plex, rk), _items(plex, md, cfg["kind"])
    ev0, t0 = H.events_size(), time.time()
    st = _scan_folder(plex, sec, folder, min(240, _w(cfg)))
    if st < 0:
        H.say("SKIP", cfg["scn"], f"the {t.label} scan did not run ({SCAN_WHY.get(st, 'unknown')}): nothing was shown")
        return None
    out = {"scan asked": Outcome(st == 200, f"HTTP {st}")}
    diff = scan_diff(f0, H._plex_facts(plex, rk))
    out["item unchanged"] = Outcome(not diff, "unchanged" if not diff else f"{len(diff)} change(s)", "; ".join(diff))
    n = _items(plex, _meta(plex, rk), cfg["kind"])
    out["one item"] = Outcome(n == 1, f"{n} item(s)", f"before the scan {items0}")
    if t.row is not None:
        id = t.row["id"]
        ev = H.tail_events(ev0, id)
        want = (ev or {}).get("want", 0)
        now = (H.row_of(id) or {}).get("state")
        ok = want == 0 and "promote_start" not in H.event_kinds(id, t0) and now == t.row["state"]
        if ev is None:
            H.say("SKIP", cfg["scn"], "no fetch: the tierfs events are not visible here, so the check cannot be made")
            out["no fetch"] = Outcome(True, NOT_COMPARED, "tierfs events not visible here")
        else:
            out["no fetch"] = Outcome(ok, f"{want} want event(s), state {now}")
        if cfg["kind"] == "episode":  # the season folder holds other episodes, which may be offloaded too
            others = _other_fetches(id, t0)
            out["no fetch of other episodes"] = (Outcome(True, NOT_COMPARED, "state DB not readable") if others is None
                                                 else Outcome(not others, f"{len(others)} other row(s) fetched",
                                                              "rows other than the item's own"))
    else:
        out["no fetch"] = Outcome(True, "local file")
        if cfg["kind"] == "episode":
            out["no fetch of other episodes"] = Outcome(True, "control")
    return out


def _other_fetches(own_id, since_ts):
    """Ids of the rows other than `own_id` that began a fetch (promote_start) since `since_ts`, or None."""
    try:
        return sorted({r[0] for r in H.dbro().execute(
            "select id from events where kind='promote_start' and ts>=? and id<>?", (since_ts, own_id))})
    except Exception:
        return None


def sc_parity_scan_intact(kind="movie"):
    """A Plex scan of the item's folder, offloaded row against the control: the item keeps its key, part, size,
    duration, match and watched count, no duplicate appears, and the scan fetches nothing."""
    _run_pair(_name("parity-scan-intact", kind), _scan_intact, need_player=False, kind=kind, touches=False)


# -- parity-thumbs-markers

def _thumbs_markers(plex, t, cfg):
    scn, rk, sh = cfg["scn"], t.rk, cfg["shared"]
    prefs = {s.get("id"): s.get("value") for s in plex.mc("/:/prefs").get("Setting") or []}
    exp = expected_features(cfg["kind"], prefs)
    if "said" not in sh:
        sh["said"] = 1
        off = [k for k, v in exp.items() if not v]
        H.say("INFO", scn, "expected from the server prefs: " + ", ".join(k for k, v in exp.items() if v)
              + (f"; not expected: {', '.join(off)}" if off else ""))
    md = _meta(plex, rk, includeMarkers=1)
    marks = [str(m.get("type") or "") for m in md.get("Marker") or []]
    out = {}
    if exp["credits"]:
        out["credits marker"] = Outcome("credits" in marks, f"{marks.count('credits')}")
    if exp["intro"]:
        out["intro marker"] = Outcome("intro" in marks, f"{marks.count('intro')}")
    if exp["bif"]:
        part = H._part(md, H._int(t.row["size"])) if t.row else H._part(md)
        st, body = plex.raw(f"/library/parts/{part['id']}/indexes/sd", limit=1 << 20) if part and part.get("id") else (0, b"")
        n, jpeg = bif_first_jpeg(body) if st == 200 else (0, False)
        out["preview thumbnails"] = Outcome(n > 0 and jpeg, f"HTTP {st}, {n} images")
    thumb = md.get("thumb") or md.get("parentThumb") or md.get("grandparentThumb")
    st, body = plex.raw(thumb, limit=4 << 20) if thumb else (0, b"")
    img = body[:3] == b"\xff\xd8\xff" or body[:8] == b"\x89PNG\r\n\x1a\n"
    out["poster"] = Outcome(st == 200 and img, f"HTTP {st}, {len(body) // 1024} KiB")
    return out


def sc_parity_thumbs_markers(kind="movie"):
    """Read-only: the markers, preview thumbnails and poster Plex made, offloaded row against the control. A
    feature the server prefs turn off is not expected; one missing on both sides is an INFO line."""
    _run_pair(_name("parity-thumbs-markers", kind), _thumbs_markers, need_player=False, kind=kind,
              optional=("credits marker", "intro marker", "preview thumbnails", "poster"), touches=False)


# -- parity-download-original

def _download_original(plex, t, cfg):
    scn, rk, row = cfg["scn"], t.rk, t.row
    md = _meta(plex, rk)
    part = (H._part(md, H._int(row["size"])) if row else None) or H._part(md)
    if not part or not part.get("key"):
        return {"answers": Outcome(False, note="no part in Plex")}
    psize, cid = H._int(part.get("size")), H.client_id("parity-download")
    src = str((row or {}).get("sha256") or "")
    if row is not None and (row.get("state") != "whole" or src):
        # the whole file, compared with the row's recorded SHA-256: the one proof that the bytes are the source's.
        # A whole row's local file is what Plex serves, so comparing with it (or with its head) proves nothing.
        H.say("INFO", scn, "the try row is downloaded whole and hashed against its recorded SHA-256 "
              + ("(it is fetched whole by the download)" if row.get("state") != "whole" else "(it is local already)"))
        r = _download(plex, part["key"], {"download": 1}, budget=_w(cfg, 10 ** 6), client=cid,
                      tick=lambda n: H.say("INFO", scn, f"downloaded {n // H.MIB} of {psize // H.MIB} MiB"))
        out = {"answers": Outcome(r["status"] in (200, 206), f"HTTP {r['status']}"),
               "size": Outcome(r["complete"] and r["n"] == psize, f"{r['n'] // H.MIB} of {psize // H.MIB} MiB in "
                               f"{int(r['secs'])} s", r["error"] and f"stopped: {r['error']}")}
        out["bytes equal the source"] = judge_bytes(r["sha"], src, r["complete"])
        if not r["complete"] and r["n"] and r["secs"]:
            rate = r["n"] / r["secs"]
            H.say("INFO", scn, f"download rate {rate / H.MIB:.1f} MiB/s: the whole file needs about "
                  f"{int(psize / max(rate, 1))} s")
        return out
    if row is not None:  # whole, and no recorded hash: ranges past the head, in the middle and at the end
        n = min(16 * H.MIB, psize)
        offs = sample_offsets(psize, H._int(row.get("head_len")), n)
        rs = [_download(plex, part["key"], {"download": 1}, rng=(at, at + n - 1), limit=n, budget=_w(cfg, 300),
                        client=cid) for at in offs]
        out = {"answers": Outcome(bool(rs) and all(r["status"] in (200, 206) for r in rs),
                                  "HTTP " + "/".join(str(r["status"]) for r in rs)),
               "size": Outcome(bool(rs) and all(r["complete"] and range_total(r["status"], r["content_range"], r["length"])
                                                == psize for r in rs), f"{len(rs)} range(s) of {n // H.MIB} MiB")}
        same = all(r["complete"] and (H._local_sha(row, at, n) in (None, r["sha"])) for at, r in zip(offs, rs))
        j = judge_bytes("", "", bool(rs) and all(r["complete"] for r in rs), sum(r["zero"] for r in rs))
        if not j.ok:
            out["bytes equal the source"] = j
        elif not same:
            out["bytes equal the source"] = Outcome(False, "differ", "a sampled range differs from the local file")
        else:  # Plex serves this very local file: equal to it proves nothing about the source
            out["bytes equal the source"] = Outcome(True, NOT_COMPARED, "the row is whole and has no recorded hash: "
                                                    "Plex and the local file are the same bytes, so there is nothing "
                                                    "to compare with the source")
            out["no zero-filled block"] = Outcome(True, "none", "sampled past the head, in the middle and at the end")
        return out
    n = min(256 * H.MIB, psize) if psize else 256 * H.MIB
    r = _download(plex, part["key"], {"download": 1}, rng=(0, n - 1), limit=n, budget=_w(cfg, 600), client=cid)
    total = range_total(r["status"], r["content_range"], r["length"])
    out = {"answers": Outcome(r["status"] in (200, 206), f"HTTP {r['status']}"),
           "size": Outcome(r["complete"] and total == psize, f"{(total or 0) // H.MIB} MiB stated, part "
                           f"{psize // H.MIB} MiB", f"first {r['n'] // H.MIB} MiB in {int(r['secs'])} s")}
    ref = _local_range_sha(_disk_file(plex, t), 0, r["n"]) if r["complete"] else None
    out["bytes equal the source"] = (Outcome(True, NOT_COMPARED, "no local file to compare") if ref is None
                                     else Outcome(ref == r["sha"], "equal" if ref == r["sha"] else "differ",
                                                  "the first bytes against the local file"))
    return out


def sc_parity_download_original(kind="movie"):
    """The original-file download (a client's Download), offloaded row against the control. The try row is
    downloaded whole and its SHA-256 compared with the one the row recorded: the only proof that a promoted file
    is the source's (a zero-filled middle differs). An offloaded row pulls the whole file from Usenet on every
    run: a sampled read could not be checked against a whole-file hash. A whole row with no recorded hash is
    sampled past its head, in the middle and at the end for zero-filled blocks (weaker, and says so); the
    control is read by its first 256 MiB against its local file."""
    _run_pair(_name("parity-download-original", kind), _download_original, need_player=False, kind=kind, split=0.85,
              touches=False)


# -- parity-download-transcoded

def _probe(path):
    """parse_probe of the file, or None when ffprobe is not here."""
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    try:
        p = subprocess.run([exe, "-v", "error", "-show_format", "-show_streams", "-of", "json", path],
                           capture_output=True, timeout=120)
        return parse_probe(json.loads(p.stdout or b"{}"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return parse_probe({})


def _queue_items(plex, qid, hdr):
    """The ids of a download queue's items: [] when the queue is gone (404), None when they cannot be read."""
    st, doc = _req(plex, "GET", f"/downloadQueue/{qid}/items", headers=hdr)
    if st == 404:
        return []
    if st != 200:
        return None
    its = ((doc or {}).get("MediaContainer") or {}).get("DownloadQueueItem") or []
    return [it.get("id") for it in its if isinstance(it, dict) and it.get("id") is not None]


def _drop_item(plex, qid, item, hdr):
    """(removed, HTTP status of the delete): the queue item is gone when its DELETE answers 2xx, or when a read of
    it answers 404 (already gone). Any other answer leaves it unproven."""
    st = _req(plex, "DELETE", f"/downloadQueue/{qid}/items/{item}", headers=hdr)[0]
    if 200 <= st < 300:
        return True, st
    return _req(plex, "GET", f"/downloadQueue/{qid}/items/{item}", headers=hdr)[0] == 404, st


def _drop_queue(plex, qid, item, hdr, out):
    """Remove the download's queue item (or, with none known, every item the queue lists) and then the queue,
    checking each answer (an `Outcome` per step in `out`). The item must be shown gone; a server without a call to
    delete a whole queue is not a failure (its items are what transcodes and holds space)."""
    items = [item] if item is not None else _queue_items(plex, qid, hdr)
    if items is None:
        out["queue item removed"] = Outcome(False, "the queue's items cannot be read")
    else:
        res = [_drop_item(plex, qid, i, hdr) for i in items]
        out["queue item removed"] = Outcome(all(ok for ok, _ in res),
                                            ", ".join(f"HTTP {st}" for _, st in res) or "none queued")
    st = _req(plex, "DELETE", f"/downloadQueue/{qid}", headers=hdr)[0]
    out["queue removed"] = Outcome(200 <= st < 300 or st in (404, 405, 501), f"HTTP {st}",
                                   "" if 200 <= st < 300 else "the server has no call to remove a queue")


def _finish_queue(plex, qid, item, hdr, out, qkey):
    """Drop the queue item and the queue (each call checked); the pending-undo record goes only once both are shown
    gone. Never raises."""
    try:
        _drop_queue(plex, qid, item, hdr, out)
    except Exception as e:
        out["queue removed"] = Outcome(False, type(e).__name__)
        return
    if all(out[k].ok for k in ("queue item removed", "queue removed") if k in out):
        journal_clear(qkey)


def _plays_through(path, scn=None):
    """Outcome: ffmpeg decodes every video keyframe of the file, and the last 30 s of its video and audio,
    without an error (what a phone does when it plays the download to the end)."""
    exe = shutil.which("ffmpeg")
    if not exe:
        if scn:
            H.say("SKIP", scn, "ffmpeg is not here: the download was not decoded")
        return Outcome(True, NOT_COMPARED, "ffmpeg is not here")
    runs = {"keyframes": [exe, "-nostdin", "-v", "error", "-skip_frame", "nokey", "-i", path, "-map", "0:v:0",
                          "-f", "null", "-"],
            "last 30 s": [exe, "-nostdin", "-v", "error", "-sseof", "-30", "-i", path, "-map", "0:v", "-map", "0:a?",
                          "-f", "null", "-"]}
    bad = []
    for name, cmd in runs.items():
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=900)
            lines = len([ln for ln in p.stderr.splitlines() if ln.strip()])
            if p.returncode != 0 or lines:
                bad.append(f"{name}: exit {p.returncode}, {lines} error line(s)")
        except (OSError, subprocess.SubprocessError) as e:
            bad.append(f"{name}: {type(e).__name__}")
    return Outcome(not bad, "decodes" if not bad else "errors", "; ".join(bad))


def _download_transcoded(plex, t, cfg):
    scn, rk, kbps = cfg["scn"], t.rk, cfg["transcode_kbps"]
    dur_ms = H._int(_meta(plex, rk).get("duration"))
    if not dur_ms:
        return {"queue": Outcome(False, note="no duration in Plex")}
    H.say("INFO", scn, f"{t.label}: the server transcodes the whole title for the download, so it reads every byte "
          "(an offloaded row is fetched whole)")
    tdir = cfg["tdl_dir"] or tempfile.gettempdir()
    est = int((kbps + 512) * 125 * dur_ms / 1000)
    try:
        free = shutil.disk_usage(tdir).free
    except OSError:
        free = 0
    if free < 1.5 * est + 512 * H.MIB:
        H.say("SKIP", scn, f"not enough free space for the download ({free // H.MIB} MiB free, about {est // H.MIB} MiB "
              "needed): set E2E_TDL_DIR to a larger folder")
        return None
    cid = H.client_id("parity-sync")
    hdr = {"X-Plex-Client-Identifier": cid, "X-Plex-Product": "Plex for Android", "X-Plex-Platform": "Android",
           "X-Plex-Device": "Android", "X-Plex-Device-Name": "e2e-harness", "X-Plex-Provides": "player,sync-target"}
    # the queue is made before its record, which holds its id: an empty queue of this harness's own client (the
    # same id on every run) transcodes nothing and holds no space. The item, which does both, is added only once
    # the record is on disk
    st, doc = _req(plex, "POST", "/downloadQueue", headers=hdr)
    if st in (404, 405, 501):
        H.say("SKIP", scn, f"this server has no download queue (HTTP {st})")
        return None
    qid = ((((doc or {}).get("MediaContainer") or {}).get("DownloadQueue") or [{}])[0]).get("id")
    out = {"queue": Outcome(st == 200 and qid is not None, f"HTTP {st}")}
    if qid is None:
        return out
    qkey = journal_add({"type": "queue", "qid": qid, "hdr": hdr})  # hdr holds no token
    if qkey is None:
        _drop_queue(plex, qid, None, hdr, out)
        H.say("SKIP", scn, "the pending-undo record cannot be written: the queue was removed again")
        return None
    params = {"keys": f"/library/metadata/{rk}", "directPlay": 0, "directStream": 1, "videoBitrate": kbps,
              "peakBitrate": kbps, "maxVideoBitrate": kbps, "videoResolution": "1280x720", "videoQuality": 60,
              "protocol": "http", "location": "lan"}
    st, doc = _req(plex, "POST", f"/downloadQueue/{qid}/add", params, hdr)
    item = ((((doc or {}).get("MediaContainer") or {}).get("AddedQueueItems") or [{}])[0]).get("id")
    out["queued"] = Outcome(st == 200 and item is not None, f"HTTP {st}")
    if item is not None:  # a kill before this leaves no item id: the replay then removes every item the queue lists
        journal_update(qkey, item=item)
    else:
        _finish_queue(plex, qid, None, hdr, out, qkey)
        return out
    try:
        t1 = last = time.time()
        status = ""
        while time.time() < cfg["end"]:
            st, doc = _req(plex, "GET", f"/downloadQueue/{qid}/items/{item}", headers=hdr)
            it = ((((doc or {}).get("MediaContainer") or {}).get("DownloadQueueItem") or [{}])[0])
            status = str(it.get("status") or "")
            if status in ("available", "error", "expired"):
                break
            if time.time() - last >= 60:
                ts = it.get("TranscodeSession") or {}
                ts = (ts[0] if ts else {}) if isinstance(ts, list) else ts
                H.say("INFO", scn, f"{t.label}: download {status or 'no status'}, transcode progress {ts.get('progress')}, "
                      f"speed {ts.get('speed')}")
                last = time.time()
            time.sleep(10)
        secs = round(time.time() - t1)
        out["transcoded"] = Outcome(status == "available", f"{status or 'no status'} after {secs} s",
                                    "the server's transcode of the whole title", n=secs)
        if status != "available":
            return out
        with tempfile.NamedTemporaryFile(dir=tdir, suffix=".e2e") as f:
            r = None
            while time.time() < cfg["end"]:
                r = _download(plex, f"/downloadQueue/{qid}/item/{item}/media", budget=max(30, cfg["end"] - time.time()),
                              client=cid, sink=f, extra=hdr)
                if r["status"] != 503:  # 503 with Retry-After: not ready yet
                    break
                f.seek(0)
                f.truncate()
                time.sleep(10)
            ok = bool(r) and r["status"] == 200 and r["complete"] and r["n"] > 0
            out["delivered"] = Outcome(ok, f"{(r or {}).get('n', 0) // H.MIB} MiB in {(r or {}).get('secs')} s",
                                       f"HTTP {(r or {}).get('status')}")
            if not ok:
                return out
            f.flush()
            probe = _probe(f.name)
            if probe is None:
                H.say("SKIP", scn, "ffprobe is not here: the format of the download was not checked")
                out["is the asked-for format"] = Outcome(True, NOT_COMPARED, "ffprobe is not here")
            else:
                good, why = judge_transcoded(probe, dur_ms, 720, kbps)
                out["is the asked-for format"] = Outcome(good, f"{probe['height']}p {probe['vcodec']} "
                                                         f"{int(probe['video_kbps'] or 0)} kbps", "; ".join(why))
            out["plays end to end"] = _plays_through(f.name, scn)
    finally:
        _finish_queue(plex, qid, item, hdr, out, qkey)
    return out


def sc_parity_download_transcoded(kind="movie"):
    """The phone sync download (a mobile client's Download at a lower quality): the item is queued, the server
    transcodes the whole title, the file is fetched, probed and decoded end to end, then the queue item is
    removed. Runs past 900 s on purpose (E2E_TDL_BUDGET_S): the server must transcode the whole title first.
    The offloaded row only, unless E2E_TDL_CONTROL=1. The offloaded row is fetched whole by the transcode."""
    scn, cfg = _name("parity-download-transcoded", kind), _cfg(kind)
    if cfg["tdl_control"]:
        _run_pair(scn, _download_transcoded, need_player=False, kind=kind, split=0.5, cap=2 * cfg["tdl_budget_s"] + 60,
                  touches=False)
    else:
        _run_single(scn, _download_transcoded, kind=kind, cap=cfg["tdl_budget_s"], touches=False)


# -- arr lifecycle and the replace during a play

ARR_FOLDER_COMMANDS = ("RescanMovie", "RefreshMovie", "RenameMovie", "RescanSeries", "RefreshSeries", "RenameSeries",
                       "RenameFiles")  # the arr commands that read an item's folder and may list another file after


class _ArrItem:
    """The arr item that holds a row's file: a Radarr movie, or Sonarr episodes of one series. `index` is the
    client's place among the arrs of its kind that register.clients_from_env builds."""

    def __init__(self, kind, client, ids, series_id=None, index=None):
        self.kind, self.c, self.ids, self.series_id, self.index = kind, client, list(ids), series_id, index

    def file(self, strict=False):
        """(file id, path, size) of the item's file now; (None, None, 0) when it has none or (unless `strict`, which
        lets the error through) the arr is not readable."""
        try:
            if self.kind == "movie":
                return H._arr_file(self.c, self.ids[0])
            ep = self.c.get(f"/api/v3/episode/{self.ids[0]}") or {}
            fid = ep.get("episodeFileId") if ep.get("hasFile") else None
            f = (self.c.get(f"/api/v3/episodefile/{fid}") or {}) if fid else {}
        except Exception:
            if strict:
                raise
            return None, None, 0
        return f.get("id"), f.get("path"), H._int(f.get("size"))

    def renames(self, file_id):
        """The pending rename ids the arr lists for our file ([] none), or None when the arr is not readable."""
        try:
            if self.kind == "movie":
                props = self.c.get("/api/v3/rename", movieId=self.ids[0])
            else:
                props = self.c.get("/api/v3/rename", seriesId=self.series_id)
        except Exception:
            return None
        return pending_rename_ids(self.kind, props, file_id)

    def command(self, which, file_ids=(), timeout=240):
        return H._arr_command(self.c, arr_commands(self.kind, self.ids, self.series_id, file_ids)[which], timeout)

    def busy(self, sweeps=False):
        """Is a command that reads this item's folder (a rescan, a refresh, a rename) still to come in the arr? One
        that names this item counts while it is queued or running. One that names no item (the arr's own scheduled
        refresh of all of them, which can run for longer than any wait here) counts only while it is queued: once
        it runs it is not waited for. `sweeps=True` asks instead whether such an all-items command runs now, for a
        caller that then looks at the item once more (_arr_follows). An error is let through."""
        one, many = ("seriesId", "seriesIds") if self.kind == "episode" else ("movieId", "movieIds")
        mine = self.series_id if self.kind == "episode" else (self.ids[0] if self.ids else None)
        for c in self.c.get("/api/v3/command") or []:
            status = str(c.get("status") or "").lower() if isinstance(c, dict) else ""
            if status not in ("queued", "started") or c.get("name") not in ARR_FOLDER_COMMANDS:
                continue
            body = c.get("body") or {}
            ids = [body[one]] if body.get(one) else list(body.get(many) or [])
            if sweeps:
                if not ids and status == "started":
                    return True
            elif mine in ids or (not ids and status == "queued"):
                return True
        return False


def _arr_item(row):
    """The _ArrItem that holds the row's library file, or None."""
    mods = H._offload_mods()
    if not mods:
        return None
    paths, register, redownload = mods
    e = os.environ
    try:
        radarrs, sonarrs = register.clients_from_env()
        arrs = redownload.Arrs(radarrs, sonarrs, paths.parse_path_map(e.get("TIERING_ARR_PATH_MAP")),
                               paths.parse_path_map(e.get("TIERING_PATH_MAP")))
        hit = arrs.find(row["lib_path"])
        if not hit or not hit.get("ids"):
            return None
        i = hit["client"]
        if hit.get("kind") == "radarr":
            return _ArrItem("movie", arrs.radarrs[i], hit["ids"], index=i)
        if hit.get("kind") == "sonarr":
            c = arrs.sonarrs[i]
            sid = (c.get(f"/api/v3/episode/{hit['ids'][0]}") or {}).get("seriesId")
            return _ArrItem("episode", c, hit["ids"], sid, index=i) if sid else None
    except Exception:
        return None
    return None


def _arr_identity(item):
    """What the arr item is, read from the arr now and independent of any file path: a movie's tmdb and imdb ids;
    an episode's series tvdb id and each episode's series, season and number. None when it cannot be read or says
    too little to tell one item from another."""
    try:
        if item.kind == "movie":
            mv = item.c.get(f"/api/v3/movie/{item.ids[0]}") or {}
            ident = {"tmdb": mv.get("tmdbId"), "imdb": mv.get("imdbId")}
            return ident if ident["tmdb"] or ident["imdb"] else None
        ser = item.c.get(f"/api/v3/series/{item.series_id}") or {}
        eps = [item.c.get(f"/api/v3/episode/{i}") or {} for i in item.ids]
    except Exception:
        return None
    rows = [[e.get("seriesId"), e.get("seasonNumber"), e.get("episodeNumber")] for e in eps]
    if not ser.get("tvdbId") or not rows or any(r[0] != item.series_id or r[2] is None for r in rows):
        return None
    return {"tvdb": ser["tvdbId"], "episodes": rows}


def _arr_ref(item):
    """What a pending-undo record keeps to find the arr item again after a kill, when the arr may list the file
    under another path (an exact-path lookup then finds nothing): the kind, the client's place, the item ids, the
    series and the identity the item must still show. None when the identity cannot be read."""
    ident = _arr_identity(item)
    if ident is None or item.index is None:
        return None
    return {"kind": item.kind, "client": item.index, "ids": list(item.ids), "series": item.series_id, "ident": ident}


def _arr_item_by_ref(ref):
    """(the _ArrItem a record's `_arr_ref` names, "") or (None, why): rebuilt from the arr clients of this
    environment, and only when the item there still shows the recorded identity (the arrs may have been
    configured in another order since)."""
    if not isinstance(ref, dict) or ref.get("kind") not in KINDS:
        return None, ("the record names no arr item (it was written by an older harness): put the link and the arr "
                      "right by hand, then drop the record with discard-undo")
    mods = H._offload_mods()
    if not mods:
        return None, "the runner's modules are not importable here"
    try:
        radarrs, sonarrs = mods[1].clients_from_env()
        i = int(ref["client"])
        if i < 0:
            raise IndexError(i)
        item = _ArrItem(ref["kind"], (radarrs if ref["kind"] == "movie" else sonarrs)[i], ref["ids"], ref.get("series"),
                        index=i)
    except Exception as e:
        return None, f"the recorded arr is not configured here ({type(e).__name__})"
    ident = _arr_identity(item)
    if ident is None:
        return None, "the recorded arr item cannot be read"
    if ident != ref.get("ident"):
        return None, "the arr item at the recorded place is not the recorded one"
    return item, ""


def _arr_row(scn, kind="movie"):
    """(plex, row, arr item, cfg) of the disposable test row of this kind, or None after a SKIP line."""
    cfg = _cfg(kind)
    if not cfg["arr_enabled"]:
        H.say("SKIP", scn, "off by default: it changes or removes a real file; set E2E_ARR_LIFECYCLE=1 to run it")
        return None
    if not cfg["arr_id"] or not cfg["arr_disposable"]:
        H.say("SKIP", scn, f"pick.json has no '{cfg['arr_role']}' entry with an id and \"disposable\": true")
        return None
    if not _tierfs_ok(scn, "the arr commands (they rescan the library)"):
        return None
    row = H.row_of(cfg["arr_id"])
    if not row or row["state"] != "offloaded":
        H.say("SKIP", scn, f"the test row is {(row or {}).get('state', 'missing')}, not offloaded")
        return None
    if row.get("kind") and row["kind"] != kind:
        H.say("SKIP", scn, f"the test row is a {row['kind']}, not a {kind}")
        return None
    item = _arr_item(row)
    if not item or item.kind != kind:
        H.say("SKIP", scn, f"no {'Sonarr episode' if kind == 'episode' else 'Radarr movie'} holds the test row's file")
        return None
    return H.Plex(), row, item, cfg


def _snapshot(id):
    """The consistency facts of a row; None for a row that is gone."""
    row = H.row_of(id)
    mods = H._offload_mods()
    if not row or not mods:
        return None
    paths = mods[0]
    pairs = paths.parse_path_map(os.environ.get("TIERING_PATH_MAP"))
    disks = paths.disk_paths(row.get("lib_path") or "", pairs)
    real = sum(1 for d in disks if os.path.isfile(d) and not os.path.islink(d))
    stub = row.get("stub_path") or ""
    man = H.manifest_of(id)
    return {"state": row["state"], "note": row.get("restore_note"), "updated_ts": row.get("updated_ts"),
            "stub": bool(stub) and os.path.isfile(stub), "manifest": man is not None,
            "link": H._link_state(row, mods), "real_local": real}


def _grace_days():
    try:
        from offload import runner
        return float(runner.Config.from_env().orphan_grace_days)
    except Exception:
        return float(os.environ.get("TIERING_ORPHAN_GRACE_DAYS") or 7)


def _lifecycle_verdict(scn, phase, before, id, wait_s=0, want=None):
    after = _poll(lambda: (lambda s: s if s and (want is None or want(s)) else None)(_snapshot(id)), wait_s) or _snapshot(id)
    if after is None:
        H.say("FAIL", scn, "the row is gone from the state DB")
        return
    bad = judge_lifecycle(phase, before, after, grace_days=_grace_days())
    H.check(scn, not bad, "tiering.db, stub and manifest consistent; no real local file removed"
            + (": " + "; ".join(bad) if bad else f" (state {after['state']}, link {after['link']})"))
    removed = [k for k, d in H.events_of(id, before["t"]) if k == "orphan_stub_removed"]
    H.check(scn, not removed, "the orphan cleanup removed nothing inside its grace")


def sc_arr_rename(kind="movie"):
    """Rename through the arr, only when the arr itself lists a pending rename. Cannot be undone through the arr."""
    scn = _name("arr-rename", kind)
    s = _arr_row(scn, kind)
    if not s:
        return
    plex, row, item, cfg = s
    fid0, path0, _ = item.file()
    ids = item.renames(fid0)
    if ids is None:
        H.say("FAIL", scn, "the arr could not be read")
        return
    if not ids:
        H.say("SKIP", scn, "the arr lists no pending rename for the test row (change its naming format first)")
        return
    before = dict(_snapshot(row["id"]), t=time.time())
    st = item.command("rename", ids)
    H.check(scn, st == "completed", f"RenameFiles ended: {st}")
    _, path1, _ = item.file()
    H.check(scn, path1 != path0, "the arr now lists the file under a new path")
    time.sleep(60)
    _lifecycle_verdict(scn, "rename", before, row["id"])


def sc_arr_upgrade(kind="movie"):
    """Ask the arr to search for a better release and wait for it to replace the file (one real download)."""
    scn = _name("arr-upgrade", kind)
    s = _arr_row(scn, kind)
    if not s:
        return
    plex, row, item, cfg = s
    snap0, fid0 = _snapshot(row["id"]), item.file()[0]
    if snap0 is None or not fid0:  # every precondition first: the search is only started when they all hold
        H.say("SKIP", scn, "the test row's state or the arr's file for it cannot be read: no search was started")
        return
    before = dict(snap0, t=time.time())
    st = item.command("search")
    H.say("INFO", scn, f"search ended: {st} (it is not cancelled here)")
    fid1 = _poll(lambda: (lambda f: f if f and f != fid0 else None)(item.file()[0]), cfg["upgrade_wait_s"], gap=30)
    if not fid1:
        H.say("SKIP", scn, f"the arr did not replace the file within {cfg['upgrade_wait_s']} s (no better release, "
              "or the cutoff is met). The search WAS started and is not cancelled: the arr may still grab a release "
              "and replace the file later")
        return
    _lifecycle_verdict(scn, "upgrade", before, row["id"], wait_s=900, want=lambda s: s["state"] == "failed")
    snap = _snapshot(row["id"]) or {}
    exp = orphan_expectation(snap.get("state"), snap.get("note"), snap.get("updated_ts"), time.time(), _grace_days())
    H.check(scn, exp == "keep", f"the row is inside the orphan grace ({exp}); rerun arr-orphans after "
            f"{_grace_days()} days to see the cleanup")


def sc_arr_delete(kind="movie"):
    """Delete the test item through Plex (removes the library link, never the stub). Cannot be undone. A Plex
    delete removes every Media of the item, so it only runs on an item with exactly one Media and one Part, that
    part being the row's file (and, for an episode, a file the arr holds under one episode)."""
    scn = _name("arr-delete", kind)
    s = _arr_row(scn, kind)
    if not s:
        return
    plex, row, item, cfg = s
    snap = _snapshot(row["id"])
    if not delete_is_safe(snap):
        H.say("SKIP", scn, f"not safe to delete: state {snap['state']}, link {snap['link']}, "
              f"{snap['real_local']} real local file(s) at the library path")
        return
    ok, why = one_media_only(_meta(plex, row["rating_key"]), row.get("lib_path"), kind)
    if ok and kind == "episode" and len(item.ids) != 1:
        ok, why = False, f"the arr holds the file under {len(item.ids)} episodes"
    if not ok:
        H.say("SKIP", scn, f"not safe to delete through Plex: {why}")
        return
    before = dict(snap, t=time.time())
    st = plex.call("DELETE", f"/library/metadata/{row['rating_key']}")[0]
    if st not in (200, 204):
        H.say("SKIP", scn, f"Plex refused the delete (HTTP {st}); media deletion may be off in its settings")
        return
    gone = _poll(lambda: plex.call("GET", f"/library/metadata/{row['rating_key']}")[0] == 404, 60)
    H.check(scn, bool(gone), "Plex dropped the item")
    time.sleep(60)
    _lifecycle_verdict(scn, "delete", before, row["id"])


def sc_arr_orphans():
    """Read-only: every 'L replaced' row inside its grace still has its stub and manifest; past the grace
    the cleanup may have removed them (it may also keep them for its own reasons, which is only reported)."""
    mods = H._offload_mods()
    if not mods:
        H.say("SKIP", "arr-orphans", "the runner's modules are not importable here")
        return
    grace, now = _grace_days(), time.time()
    rows = [dict(r) for r in H.dbro().execute(
        "select id, state, restore_note, updated_ts, stub_path from files where restore_note=?", (ORPHAN_NOTE,))]
    early = kept_due = n_keep = 0
    for r in rows:
        exp = orphan_expectation(r["state"], r["restore_note"], r["updated_ts"], now, grace)
        has = bool(r.get("stub_path")) and os.path.isfile(r["stub_path"]) and H.manifest_of(r["id"]) is not None
        if exp == "keep":
            n_keep += 1
            early += 0 if has else 1
        elif exp == "due" and has:
            kept_due += 1
    H.say("INFO", "arr-orphans", f"'{ORPHAN_NOTE}' rows: {len(rows)}, inside grace {n_keep}, past grace but still kept {kept_due} "
          f"(grace {grace} days)")
    H.check("arr-orphans", early == 0, f"no stub or manifest removed inside the grace ({early} early)")


def _our_link(row):
    """The row's library link on this host when it is our tierfs link on exactly one disk, else None."""
    mods = H._offload_mods()
    if not mods:
        return None
    paths, register, _ = mods
    d = paths.disk_paths(row.get("lib_path") or "", paths.parse_path_map(os.environ.get("TIERING_PATH_MAP")))
    if len(d) != 1 or not os.path.islink(d[0]) or register._tierfs_link_id(d[0]) != row["id"]:
        return None
    return d[0]


def _replace(scn, plex, item, mode, pend, link, dst, fid, path0, cfg):
    """Do the replace while the play runs. True when it took place, False after a FAIL line, None after a SKIP."""
    if mode in ("rename", "move") and not _tierfs_ok(scn, f"the {mode} (the arr rescans after it)"):
        return None
    if mode == "rename":
        st = item.command("rename", pend)
        if not H.check(scn, st == "completed", f"rename: the arr's RenameFiles ended {st}"):
            return False
        now = item.file()[1]
        return H.check(scn, bool(now) and now != path0,
                       "rename: the arr lists the file under a new path (RenameFiles can end 'completed' and rename nothing)")
    if mode == "move":
        try:
            _move_link(link, dst)
        except OSError as e:
            return H.check(scn, False, f"move: the library link could not be renamed ({type(e).__name__})")
        st = item.command("rescan")
        return H.check(scn, os.path.islink(dst) and not os.path.lexists(link),
                       f"move: the library link has a new name in the same folder (arr rescan {st})")
    H.player_cmd(plex, "/player/playback/pause", {"type": "video"})
    st = item.command("search")
    H.say("INFO", scn, f"upgrade: search ended {st}; the play is paused while the arr fetches a better release (up to "
          f"{cfg['upgrade_wait_s']} s, outside the play budget: a release download takes its own time)")
    got = _poll(lambda: (lambda f: f if f[0] and f[0] != fid else None)(item.file()), cfg["upgrade_wait_s"], gap=30)
    if not got:
        H.say("SKIP", scn, f"the arr did not replace the file within {cfg['upgrade_wait_s']} s (no better release, or "
              "the cutoff is met). The search WAS started and is not cancelled: the arr may still grab a release and "
              "replace the file later")
        return None
    H.player_cmd(plex, "/player/playback/play", {"type": "video"})
    return True


ARR_FILE_KEYS = ("quality", "releaseGroup", "sceneName", "edition", "languages", "indexerFlags")


def _arr_record(item):
    """What the arr holds about the item's file (its quality, release group, scene name, languages) and whether
    the item is monitored, for putting back after a rescan re-imports the file under a new record. None when it
    cannot be read."""
    try:
        if item.kind == "movie":
            mv = item.c.get(f"/api/v3/movie/{item.ids[0]}") or {}
            f, mon = mv.get("movieFile") or {}, mv.get("monitored")
        else:
            ep = item.c.get(f"/api/v3/episode/{item.ids[0]}") or {}
            fid = ep.get("episodeFileId") if ep.get("hasFile") else None
            f, mon = ((item.c.get(f"/api/v3/episodefile/{fid}") or {}) if fid else {}), ep.get("monitored")
    except Exception:
        return None
    if not f.get("id"):
        return None
    return {"monitored": mon, "file": {k: f[k] for k in ARR_FILE_KEYS if k in f}}


def _arr_restore(item, snap):
    """Put the arr's record of the file (see _arr_record) and the monitored flag back on the file it lists now,
    through its own API (no re-import), and read both back. (ok, why); `why` names fields only."""
    try:
        fid = item.file()[0]
        if not fid:
            return False, "the arr lists no file"
        mov = item.kind == "movie"
        fbase, ibase = ("/api/v3/moviefile", "/api/v3/movie") if mov else ("/api/v3/episodefile", "/api/v3/episode")
        iid = item.ids[0]
        want = snap.get("file") or {}
        cur = item.c.get(f"{fbase}/{fid}") or {}
        if any(cur.get(k) != v for k, v in want.items()):
            item.c.put(f"{fbase}/{fid}", dict(cur, **want))
        mon = snap.get("monitored")
        if mon is not None:
            res = item.c.get(f"{ibase}/{iid}") or {}
            if res.get("monitored") != mon:
                item.c.put(f"{ibase}/{iid}", dict(res, monitored=mon))
        now, bad = _arr_record(item), []
        if now is None:
            return False, "the arr's record cannot be read back"
        bad += [k for k, v in want.items() if now["file"].get(k) != v]
        if mon is not None and now["monitored"] != mon:
            bad.append("monitored")
        return (not bad), ("the arr's record differs in " + ", ".join(bad) if bad else "")
    except Exception as e:
        return False, f"the arr's record could not be put back ({type(e).__name__})"


def _find_our_link(folder, id, register, prefer=()):
    """The one symlink in `folder` that is row `id`'s tierfs link (first among `prefer`, else the only one in the
    folder), or None. A link of another row, or a file that is not a link, is never returned."""
    def ours(path):
        return bool(path) and os.path.islink(path) and register._tierfs_link_id(path) == id
    for c in prefer:
        if ours(c):
            return c
    try:
        found = [os.path.join(folder, n) for n in sorted(os.listdir(folder)) if ours(os.path.join(folder, n))]
    except OSError:
        return None
    return found[0] if len(found) == 1 else None


def _move_link(src, dst):
    """Give the link at `src` the name `dst`, never replacing anything at `dst` (a rename would: something made
    there after the last look would be lost). A second name for the symlink itself is made first, which fails when
    `dst` exists (on a file system without hard links to a symlink, a new symlink with the same target), then
    `src` goes. The two calls are not one step: SIGTERM, SIGHUP and SIGINT are held back around them, in the
    calling thread, and delivered right after. That narrows the gap and does not close it: a SIGKILL, or a signal
    taken by another thread that is still alive (a range read that outlived its join), can leave both names.
    _undo_replace then removes the second (_drop_twins), in the run's own cleanup and in the replay."""
    block = getattr(signal, "pthread_sigmask", None)
    old = block(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGHUP, signal.SIGINT}) if block else None
    try:
        try:
            os.link(src, dst, follow_symlinks=False)
        except FileExistsError:
            raise
        except OSError:
            os.symlink(os.readlink(src), dst)
        os.unlink(src)
    finally:
        if block:
            block(signal.SIG_SETMASK, old)


def _drop_twins(link, recorded):
    """Remove every second name of the link at `link`: what a SIGKILL between the two calls of _move_link leaves,
    in either direction. A second name is another entry of the folder that is the same symlink (one inode: only a
    hard link of the link itself is that), or, where _move_link had to make a new symlink, one of the names
    `recorded` in the pending-undo record that is a symlink with the same target. Nothing else is touched, and the
    link at `link` stays. How many were removed."""
    folder, st, n = os.path.dirname(link), os.lstat(link), 0
    for name in sorted(os.listdir(folder)):
        p = os.path.join(folder, name)
        if p != link and os.path.islink(p) and os.path.samestat(os.lstat(p), st):
            os.unlink(p)
            n += 1
    for p in dict.fromkeys(x for x in recorded if x and x != link and os.path.dirname(x) == folder):
        if os.path.islink(p) and os.readlink(p) == os.readlink(link):
            os.unlink(p)
            n += 1
    return n


def _arr_follows(item, path0):
    """Have the arr list the file at `path0` and wait until it does, with no rescan or rename of the item still
    queued or running (one queued before the link went back can run after a first look and list the moved name
    again). The arr's own refresh of all its items is waited for only while it is queued; while one runs, the path
    is looked at a second time ARR_SETTLE_S later (what it read of this folder before the link went back would
    show by then). The arr is read here, AFTER the link is back: what it listed before proves nothing, and an arr
    that cannot be read is sent nothing. A rescan is sent whenever it lists another path. (ok, why)."""
    end, sent, st = time.time() + ARR_FOLLOW_S, 0, "not sent"

    def listed():
        busy = item.busy()
        return busy, (not busy and item.file(strict=True)[1] == path0)
    try:
        while True:
            busy, ok = listed()
            if ok and item.busy(sweeps=True):
                time.sleep(ARR_SETTLE_S)
                busy, ok = listed()
            if ok:
                return True, ""
            if time.time() >= end:
                if busy:
                    return False, (f"the arr still has a rescan or rename of the item queued or running after "
                                   f"{ARR_FOLLOW_S} s: it is not shown to list the original path")
                return False, (f"the arr did not list the original path again within {ARR_FOLLOW_S} s "
                               f"({sent} rescan(s), the last {st})")
            if busy or sent >= 3:
                time.sleep(10)
            else:
                st, sent = item.command("rescan"), sent + 1
    except Exception as e:
        return False, f"the arr cannot be read ({type(e).__name__}): it is not shown to list the original path"


def _plex_names(plex, rk):
    """The base names of the parts of `rk` that Plex lists as available now (a set), or None when the item cannot
    be read."""
    md = _meta(plex, rk, checkFiles=1)
    if not md:
        return None
    return {os.path.basename(p.get("file") or "") for m in md.get("Media") or [] for p in m.get("Part") or []
            if p.get("exists") not in (False, 0, "0") and p.get("accessible") not in (False, 0, "0")}


def _plex_follows(plex, sec, folder, rk, base, others):
    """Have Plex scan the folder (again every minute, only while tierfs is healthy) and wait until it lists the
    item's file as available under `base` and under none of `others`, the names the link had meanwhile. (ok, why).
    With no `rk` (a record of an older run names no item) the scan is all there is."""
    end = time.time() + PLEX_FOLLOW_S

    def listed():
        got = _plex_names(plex, rk)
        return got is not None and base in got and not (set(others) & got)
    while True:
        if not _plex_refresh(plex, sec, folder):
            return False, "the link and the arr are back, but tierfs went down: Plex was not asked to scan (the next run does)"
        if not rk:
            return True, ""
        if _poll(listed, max(1, min(60, end - time.time())), gap=5):
            return True, ""
        if time.time() >= end:
            return False, ("the link and the arr are back, but Plex was not shown to list the file under its "
                           f"original name alone within {PLEX_FOLLOW_S} s (the next run scans again)")


def _undo_replace(plex, item, row, link, dst, path0, md, ctx=None, key=None):
    """Put the library link back at its original name by itself (no help from the runner, which re-points a row's
    path only once an hour), have the arr and Plex follow, and show that they did. It looks at what is there and
    does what is left, so it can run again after a kill at any point of the move or of an earlier undo. The link is
    only moved when the arr can be told in the same step: the arr item is known and answers, and tierfs is healthy
    (no rescan or scan runs while it is not); otherwise nothing is touched and the record stays for the next run.
    The link found must be THIS row's tierfs link, and nothing is overwritten. In order:
      - the name the link is taken from is written to the pending-undo record `key`, then the link is moved;
      - a second name of the link (a SIGKILL inside a move leaves both) is removed;
      - the arr is read, rescanned while it lists another path, and waited for until it lists the original one
        with no rescan still to run (_arr_follows);
      - the arr's record of the file (quality, release group, monitored) is compared with the snapshot and put
        back, whatever path the arr listed (a rescan that already ran re-imported the file under a new record);
      - Plex scans the folder and must list the file under its original name and under no name the link had.
    (ok, why); `why` holds no names. The caller clears the record, and only on ok."""
    id, ctx = row["id"], ctx or {}
    reg = (H._offload_mods() or (None, None, None))[1]
    if reg is None:
        return False, "the runner's modules are not importable here"
    if item is None:
        return False, "the arr item that holds the file cannot be found: the link is left where it is"
    try:
        listed = item.file(strict=True)[1]
    except Exception as e:
        return False, f"the arr cannot be read ({type(e).__name__}): the link is left where it is"

    def ours(path):
        return bool(path) and os.path.islink(path) and reg._tierfs_link_id(path) == id
    names = [dst, ctx.get("back"), os.path.join(os.path.dirname(link), os.path.basename(listed)) if listed else None]
    cur = None
    if not ours(link):
        if os.path.lexists(link):
            return False, "something that is not this row's link stands at the original name: left alone"
        cur = _find_our_link(os.path.dirname(link), id, reg, [c for c in names if c and c != link])
        if cur is None:
            return False, "the renamed link was not found (or is not the only link of this row in the folder)"
    if not H.tierfs_healthy():
        return False, ("tierfs is not healthy: the link is left where it is and the arr and Plex are not asked to "
                       "rescan (the next run does all of it)")
    try:
        if cur is not None:
            if key and not journal_update(key, back=cur):
                return False, "the pending-undo record could not be written: the link is left where it is"
            _move_link(cur, link)
            if not ours(link):
                return False, "the link at the original name is not this row's"
            names.append(cur)
        _drop_twins(link, [dst, ctx.get("back"), cur])
    except OSError as e:
        return False, f"the link could not be put back ({type(e).__name__})"
    ok, why = _arr_follows(item, path0)
    if not ok:
        return False, why
    snap = ctx.get("arr")
    if snap:
        ok, why = _arr_restore(item, snap)
        if not ok:
            return False, why
    sec = (md or {}).get("librarySectionID") or ctx.get("sec")
    folder = os.path.dirname((H._part(md or {}) or {}).get("file") or "") or ctx.get("folder")
    base = os.path.basename(link)
    return _plex_follows(plex, sec, folder, (md or {}).get("ratingKey") or ctx.get("rk"), base,
                         {os.path.basename(n) for n in names if n} - {base})


def sc_parity_replace_during_play(kind="movie"):
    """The library file is replaced in the background while a viewer plays it, as the arrs do: renamed by the arr
    (when it lists a pending rename), moved to a new name in the same folder (then the arr rescans), or upgraded
    to a new release (E2E_REPLACE_MODE). The play runs from the start, in the local head, during the replace, then
    seeks 60 s past the head into bytes that are only on the remote: it must go on without a restart (after an upgrade,
    whose arr deletes the old file, a fresh play at that point must work instead). Then Plex (same item, no duplicate, watched state and match kept, the new name listed), the arr and the
    row must follow. Needs E2E_ARR_LIFECYCLE=1 and the disposable test row. A rename that leaves the name
    unchanged is a FAIL. The rename and the move are UNDONE at the end, pass or fail: the link goes back to its
    original name, the arr rescans, its record of the file is put back, and the run checks that the arr lists the
    original path; while the arr or tierfs is down nothing is moved and the record waits for the next run. When it
    cannot be shown it prints a RESTORE FAILED line with the row id and exits non-zero. An upgrade cannot be undone
    (the arr deletes the old file). The test row's watched state is put back and read back. The test row is
    fetched whole by the play."""
    scn = _name("parity-replace-during-play", kind)
    s = _arr_row(scn, kind)
    if not s:
        return
    plex, row, item, cfg = s
    if not H.player_client(plex):
        H.say("FAIL", scn, "the sandbox player is not listed in /clients (run job 0350 first)")
        return
    rk = str(row.get("rating_key") or "")
    md = _meta(plex, rk) if rk else {}
    size, head, tail = H._int(row["size"]), H._int(row.get("head_len")), H._int(row.get("tail_len"))
    target = H._ms_at(md, row, head) + 60_000 if md else 0
    if not md or not H._int(md.get("duration")) or target >= H._ms_at(md, row, size - tail) - 30_000:
        H.say("SKIP", scn, "the test row has no remote middle to seek into (or is not in Plex)")
        return
    fid, path0, _ = item.file()
    if not path0:
        H.say("SKIP", scn, "the arr lists no file for the test row")
        return
    mode, pend = cfg["replace_mode"], item.renames(fid) or []
    if mode == "auto":
        mode = "rename" if pend else "move"
    if mode == "rename" and not pend:
        H.say("SKIP", scn, "the arr lists no pending rename for the test row (change its naming format first, or set "
              "E2E_REPLACE_MODE=move)")
        return
    link = dst = None
    if mode in ("rename", "move"):  # both are undone at the end by putting this link back
        link = _our_link(row)
        if not link:
            H.say("SKIP", scn, f"the test row's library path is not our tierfs link on exactly one disk: the {mode} "
                  "could not be undone, so it is not started")
            return
        if kind == "episode" and os.environ.get("E2E_ALLOW_SERIES_RESCAN") != "1":
            H.say("SKIP", scn, f"the {mode}'s undo needs an arr rescan, and Sonarr can only rescan a whole series (every "
                  "episode's link): set E2E_ALLOW_SERIES_RESCAN=1 to allow it")
            return
    if mode == "move":
        dst = moved_name(link)
        if os.path.lexists(dst):
            H.say("SKIP", scn, "a file already sits at the moved name; nothing is overwritten")
            return
    why = _touch_blocker(plex, [Title("test row", rk, row)], kind)
    if why:
        H.say("SKIP", scn, why)
        return
    snap = _read_state(plex, rk)
    if snap is None:
        H.say("FAIL", scn, "the test row's watched state cannot be read: nothing was run")
        return
    arrsnap = _arr_record(item) if link else None
    ref = _arr_ref(item) if link else None
    if link and (arrsnap is None or ref is None):
        H.say("SKIP", scn, "the arr's record of the test row's file or its item's identity cannot be read, so the "
              f"{mode} could not be undone after a kill: it is not started")
        return
    kw = journal_add({"type": "watched", "rk": rk, "snap": snap})
    kl = None
    if link:  # on disk BEFORE the first change: a kill after it leaves the next run what it needs to undo it
        kl = journal_add({"type": "link", "id": row["id"], "link": link, "dst": dst, "path0": path0, "arr": arrsnap,
                          "arr_ref": ref, "rk": rk, "sec": md.get("librarySectionID"),
                          "folder": os.path.dirname((H._part(md) or {}).get("file") or "")})
    if kw is None or (link and kl is None):
        journal_clear(kw)
        journal_clear(kl)
        H.say("SKIP", scn, "the pending-undo record cannot be written: nothing was changed")
        return
    failed = False
    _OWN[str(rk)] = kw  # the play's state is noted in the record as the harness's own (_stop)
    try:
        _replace_play(scn, plex, row, item, cfg, kind, md, mode, pend, link, dst, fid, path0, target)
    finally:
        # the undo of the file first (the report may fail: a closed pipe, a Plex that does not answer), then the
        # report; every step in its own try, so one that raises (even a kill) does not skip the rest
        cl = _Cleanup()
        cl.run(lambda: _stop(plex))
        if link:
            ok, why = cl.run(lambda: _undo_replace(plex, item, row, link, dst, path0, md, ctx={"arr": arrsnap}, key=kl),
                             lambda e: (False, type(e).__name__)) or (False, "interrupted")
            failed = not ok
            if ok:  # shown back on the disk, in the arr and in Plex: only now does its record go
                cl.run(lambda: journal_clear(kl))
            cl.run(lambda: H.say("INFO" if ok else "FAIL", scn,
                                 f"{mode} undone: {'the original name is back' if ok else why}"))
        if cl.run(lambda: _restore_report(scn, plex, "test row", rk, snap, kw),
                  lambda e: H.say("FAIL", scn, f"the test row's watched state was NOT put back ({type(e).__name__})")):
            cl.run(lambda: journal_clear(kw))
        _OWN.pop(str(rk), None)
        if failed:
            cl.run(lambda: H.emit(f"RESTORE FAILED row {row['id']}"))
        cl.done()
        if failed:
            raise SystemExit(3)


def report_replace(scn, checks, runner_on):
    """One line per replace check. "row follows" is only INFO while the runner is paused: the runner is what
    re-points a row after a rename or a move, and arr-move-follow checks that with it running."""
    for name, (ok, text) in checks.items():
        if name == "row follows" and not runner_on:
            H.say("INFO", scn, f"{name}: {text} (not judged: the runner is paused, and it is what follows the file; "
                  "arr-move-follow checks it with the runner running)")
        else:
            H.check(scn, ok, f"{name}: {text}")


def _replace_play(scn, plex, row, item, cfg, kind, md, mode, pend, link, dst, fid, path0, target):
    rk = str(row.get("rating_key") or "")
    before = _replace_facts(plex, rk, kind)
    t0, ev0 = time.time(), H.events_size()
    H.say("INFO", scn, f"mode {mode}; row state at the start: {row['state']}; the seek goes to {target // 1000}s, 60 s "
          "past the local head")
    H.detail(f"{scn}: id={row['id']} rk={rk} mode={mode}")
    title, new_base, new_size, done = Title("offload", rk, row), "", None, None
    end = t0 + cfg["replace_budget_s"]
    try:
        if not _begin(scn, plex, title, offset_ms=0):  # from the start: the play stays in the head during the replace
            H.say("FAIL", scn, "no playing session for the test row")
            return
        if not H.check(scn, H.wait_advancing(plex, rk, min(120, max(0, end - time.time()))) is not None,
                       "the play runs inside the local head"):
            return
        done = _replace(scn, plex, item, mode, pend, link, dst, fid, path0, cfg)
        if not done:
            return
        if mode == "upgrade":
            end = time.time() + cfg["replace_budget_s"]
        nf = item.file()
        new_base = os.path.basename(nf[1]) if nf[1] and nf[1] != path0 else os.path.basename(dst or path0)
        new_size = nf[2] if mode == "upgrade" else None
        sec, folder = md.get("librarySectionID"), os.path.dirname((H._part(md) or {}).get("file") or "")
        if sec and folder and not _plex_refresh(plex, sec, folder):  # what the arr's notify or Plex asks for
            H.say("SKIP", scn, "tierfs is not healthy: the scan Plex needs to follow the new name was not run (the "
                  "link is put back next)")
            return
        early = len(H.want_offsets(ev0, row["id"]))
        H.say("INFO", scn, f"fetch requests (wants) before the seek: {early}"
              + (" (the play left the head before the replace ended: the fetch began on the old name)" if early else ""))
        H.player_cmd(plex, "/player/playback/seekTo", {"offset": int(target), "type": "video"})
        w = H.wait_advancing(plex, rk, max(30, min(300, (end - time.time()) / 2)), near_ms=target)
        text = (f"the play goes on past the local head after the {mode}, without a restart"
                + (f" ({int(w)} s after the seek)" if w is not None else ""))
        if mode == "upgrade":  # the arr deletes the old file: a local file's play may not go on either
            H.say("INFO", scn, text + f": {w is not None}")
        else:
            H.check(scn, w is not None, text)
        if w is None or mode == "upgrade":
            _poll(lambda: any(b == new_base and ok for b, _, ok in _replace_facts(plex, rk, kind)["bases"]),
                  min(60, max(0, end - time.time())), gap=10)
            _stop(plex)
            ok = _begin(scn, plex, title, offset_ms=target)
            w2 = H.wait_advancing(plex, rk, max(30, min(300, end - time.time())), near_ms=target) if ok else None
            H.check(scn, w2 is not None, ("" if mode == "upgrade" else "diagnostic: ")
                    + f"a fresh play at the same point works after the {mode}")
    finally:
        _stop(plex)
    if not done:
        return

    runner = _runner_on()  # paused (as the parity driver runs it), nothing re-points the row: not waited for

    def settled():
        a, r = _replace_facts(plex, rk, kind), H.row_of(row["id"])
        named = any(b == new_base and ok for b, _, ok in a["bases"])
        follows = mode == "upgrade" or not runner or os.path.basename((r or {}).get("lib_path") or "") == new_base
        return (a, r) if named and follows else None

    after, row_after = _poll(settled, max(0, end - time.time()), gap=15) or (_replace_facts(plex, rk, kind),
                                                                             H.row_of(row["id"]))
    report_replace(scn, replace_checks(mode, before, after, new_base, row_after, new_size), runner)
    nf = item.file()
    lists = bool(nf[1]) and os.path.basename(nf[1]) == new_base
    if mode == "rename":
        H.check(scn, lists, "the arr lists the file under its new name")
    else:
        H.say("INFO", scn, f"the arr lists the file under the new name: {lists}")
    if mode == "upgrade":
        H.say("INFO", scn, f"events since the start: {sorted(set(H.event_kinds(row['id'], t0))) or 'none'}")
    elif H.row_of(row["id"]):
        H._end(scn, row["id"], t0, ev0)
    else:
        H.say("FAIL", scn, "the test row is gone from the state DB")
    H.say("INFO", scn, f"runtime {int(time.time() - t0)} s (budget {cfg['replace_budget_s']} s"
          + (", plus the arr's download" if mode == "upgrade" else "") + ")")


FOLLOW_S = 300  # how long the row gets to follow a moved link: the runner's next pass (60 s apart) and one arr lookup
PASS_WAIT_S = 180  # how long a move waits for the end of a runner pass


def _runner_on():
    """True when the runner runs and applies: no pause file, and its /healthz answers with apply on. Only a running
    runner re-points a row's library path after the arr moved its link (_l_gone, _l_moved); every other parity
    scenario runs with it paused."""
    if os.path.exists(os.environ.get("SUPERVISE_PAUSE_FILE") or "/state/runner.paused"):
        return False
    h = H.health()
    return bool(h) and h.get("apply") is True


def _after_a_pass(timeout=PASS_WAIT_S):
    """Wait until a runner pass that began after this call has ended (a pass that ends sets last_ok_pass_ts to its own
    start, last_pass_ts), so a change made right after has the pause between two passes to settle in before the runner
    looks: a missing link the runner looks up before the arr lists its new path is not looked up again for an hour.
    True when such a pass was seen."""
    n0 = (H.health() or {}).get("passes")

    def ended():
        h = H.health() or {}
        return (n0 is not None and (h.get("passes") or 0) > n0 and h.get("last_pass_ts") is not None
                and h.get("last_pass_ts") == h.get("last_ok_pass_ts"))
    return bool(_poll(ended, timeout, gap=2))


FOLLOW_STATES = ("offloaded", "promoting", "whole")


def _row_at(id, base):
    """The row when its library path is named `base`, else None. Offloaded, promoting or whole all count: a read of
    the file at its new name (the arr analyses a file it has not seen before) promotes it, and the path must follow
    either way. A failed or missing row does not."""
    r = H.row_of(id)
    return r if r and r["state"] in FOLLOW_STATES and os.path.basename(r.get("lib_path") or "") == base else None


def _move_follow(scn, row, item, link, dst):
    """The move and the follow. True when the link was moved (the caller undoes it), False when nothing changed."""
    if not _after_a_pass():
        H.say("INFO", scn, f"no runner pass was seen to end within {PASS_WAIT_S} s: the move goes ahead")
    if not _tierfs_ok(scn, "the move (the arr rescans after it)"):
        return False
    try:
        _move_link(link, dst)
    except OSError as e:
        H.say("FAIL", scn, f"the library link could not be renamed ({type(e).__name__}): nothing changed")
        return False
    t1, base = time.time(), os.path.basename(dst)
    st = item.command("rescan")
    listed = item.file()[1]
    H.check(scn, bool(listed) and os.path.basename(listed) == base,
            f"the arr lists the link under its new name after its rescan (rescan {st}, {int(time.time() - t1)} s)")
    got = _poll(lambda: _row_at(row["id"], base), max(0, t1 + FOLLOW_S - time.time()), gap=5)
    H.check(scn, got is not None, f"the row's library path follows the moved link ({int(time.time() - t1)} s, budget "
            f"{FOLLOW_S} s)")
    if got is not None and got["state"] != "offloaded":
        H.say("INFO", scn, f"the row is {got['state']} after the move: a read at the new name (such as the arr's "
              "media analysis) promotes it")
    H.check(scn, "l_moved" in H.event_kinds(row["id"], t1), "the runner logged the follow (l_moved)")
    return True


def sc_arr_move_follow(kind="movie"):
    """The runner follows a library link the arr has at a new name, as after a rename by hand or by another tool:
    the test row's link is given a new name in its folder, the arr rescans, and, with the runner RUNNING, the row's
    library path must follow it within FOLLOW_S with an l_moved event; then the move is undone (the link back at its
    original name, the arr and Plex shown to follow) and the row must follow back. The other parity scenarios pause
    the runner, so this is where the follow is checked. Needs E2E_ARR_LIFECYCLE=1, the disposable test row, and the
    runner running (SKIP when paused). Each move waits for the end of a runner pass, so the arr's rescan lands in the
    pause between two passes. The undo is replace-during-play's: a kill leaves the pending-undo record for the next
    run, and an undo that cannot be shown prints RESTORE FAILED with the row id and exits non-zero. Nothing plays."""
    scn = _name("arr-move-follow", kind)
    if not _runner_on():
        H.say("SKIP", scn, "the runner is paused or not running: it is what follows a moved link, so this runs only "
              "with it running")
        return
    s = _arr_row(scn, kind)
    if not s:
        return
    plex, row, item, cfg = s
    link = _our_link(row)
    if not link:
        H.say("SKIP", scn, "the test row's library path is not our tierfs link on exactly one disk: the move could not "
              "be undone, so it is not started")
        return
    if kind == "episode" and os.environ.get("E2E_ALLOW_SERIES_RESCAN") != "1":
        H.say("SKIP", scn, "the move needs an arr rescan, and Sonarr can only rescan a whole series (every episode's "
              "link): set E2E_ALLOW_SERIES_RESCAN=1 to allow it")
        return
    _fid, path0, _ = item.file()
    if not path0:
        H.say("SKIP", scn, "the arr lists no file for the test row")
        return
    dst = moved_name(link)
    if os.path.lexists(dst):
        H.say("SKIP", scn, "a file already sits at the moved name; nothing is overwritten")
        return
    rk = str(row.get("rating_key") or "")
    why = _touch_blocker(plex, [Title("test row", rk, row)], kind)
    if why:
        H.say("SKIP", scn, why)
        return
    md = (_meta(plex, rk) if rk else {}) or {}
    arrsnap, ref = _arr_record(item), _arr_ref(item)
    if arrsnap is None or ref is None:
        H.say("SKIP", scn, "the arr's record of the test row's file or its item's identity cannot be read, so the move "
              "could not be undone after a kill: it is not started")
        return
    kl = journal_add({"type": "link", "id": row["id"], "link": link, "dst": dst, "path0": path0, "arr": arrsnap,
                      "arr_ref": ref, "rk": rk, "sec": md.get("librarySectionID"),
                      "folder": os.path.dirname((H._part(md) or {}).get("file") or "")})
    if kl is None:
        H.say("SKIP", scn, "the pending-undo record cannot be written: nothing was changed")
        return
    t0, ev0, moved = time.time(), H.events_size(), False
    try:
        moved = _move_follow(scn, row, item, link, dst)
    finally:
        cl, ok, why = _Cleanup(), True, ""
        if moved or os.path.lexists(dst):
            if not cl.run(_after_a_pass):
                cl.run(lambda: H.say("INFO", scn, f"no runner pass was seen to end within {PASS_WAIT_S} s: the undo "
                                     "goes ahead"))
            ok, why = cl.run(lambda: _undo_replace(plex, item, row, link, dst, path0, md, ctx={"arr": arrsnap}, key=kl),
                             lambda e: (False, type(e).__name__)) or (False, "interrupted")
            cl.run(lambda: H.say("INFO" if ok else "FAIL", scn,
                                 f"move undone: {'the original name is back' if ok else why}"))
        if ok:  # shown back on the disk, in the arr and in Plex (or never moved): only now does its record go
            cl.run(lambda: journal_clear(kl))
        if ok and moved:
            back = cl.run(lambda: _poll(lambda: _row_at(row["id"], os.path.basename(link)), FOLLOW_S, gap=5))
            cl.run(lambda: H.check(scn, back is not None, "the row follows the link back to its original name"))
            if cl.run(lambda: H.row_of(row["id"])):
                cl.run(lambda: H._end(scn, row["id"], t0, ev0))
            else:
                cl.run(lambda: H.say("FAIL", scn, "the test row is gone from the state DB"))
        if not ok:
            cl.run(lambda: H.emit(f"RESTORE FAILED row {row['id']}"))
        cl.done()
        if not ok:
            raise SystemExit(3)


BASE = {"parity-watched": sc_parity_watched, "parity-audio": sc_parity_audio,
        "parity-subtitle": sc_parity_subtitle, "parity-seek": sc_parity_seek,
        "parity-directplay": sc_parity_directplay, "parity-transcode": sc_parity_transcode,
        "parity-resume": sc_parity_resume, "parity-two-streams": sc_parity_two_streams,
        "parity-first-frame": sc_parity_first_frame, "parity-ondeck": sc_parity_ondeck,
        "parity-scan-intact": sc_parity_scan_intact, "parity-thumbs-markers": sc_parity_thumbs_markers,
        "parity-download-original": sc_parity_download_original,
        "parity-download-transcoded": sc_parity_download_transcoded,
        "parity-replace-during-play": sc_parity_replace_during_play,
        "arr-rename": sc_arr_rename, "arr-upgrade": sc_arr_upgrade, "arr-delete": sc_arr_delete,
        "arr-move-follow": sc_arr_move_follow}
SCENARIOS = dict(BASE, **{"arr-orphans": sc_arr_orphans})
SCENARIOS.update({name + "-episode": functools.partial(fn, kind="episode") for name, fn in BASE.items()})


def register(host, scen):
    """Called by plex_e2e: keep the host's helpers and add the scenarios to its table."""
    global H
    H = host
    host.PRE_RUN = replay_pending  # the host replays what a killed run left before it runs anything
    host.UNDO_CMDS = {"pending-undo": cmd_pending_undo, "discard-undo": cmd_discard_undo}
    scen.update(SCENARIOS)
