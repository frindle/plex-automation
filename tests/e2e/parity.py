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
Only `parity` is a PASS.

Scenarios (all read their targets from the environment or pick.json, never from this file):
  parity-watched   part play, stop: view offset, continue watching, On Deck, mark watched / unwatched
  parity-audio     audio track switch on a multi-audio title (SKIP with a reason when one track)
  parity-subtitle  an external .srt added after the offload: refresh, select by part PUT, render, remove
  parity-seek      target vs reported position at 5 points, within a tolerance, against the control
  arr-rename, arr-upgrade, arr-delete   arr lifecycle on a disposable test row (OFF unless E2E_ARR_LIFECYCLE=1)
  arr-orphans      read-only: the orphan cleanup respected its grace on every "L replaced" row

Environment (besides the harness's own):
  E2E_CONTROL_RK        rating key of a local (whole, never offloaded) control title of the same container and
                        video codec; or a "control" entry in pick.json ({"id": <row id>}) whose row is whole
  E2E_SEEK_POINTS       fractions of the duration to seek to, in order (default 0.5,0.9,0.1,0.7,0.3)
  E2E_SEEK_TOL_MS       allowed distance between target and reported position (default 5000)
  E2E_ARR_LIFECYCLE=1   needed by arr-rename, arr-upgrade, arr-delete
  E2E_ARR_ROLE          pick.json role of the disposable test row (default arrtest); the entry must say
                        "disposable": true next to its "id"
  E2E_ARR_UPGRADE_WAIT_S  how long arr-upgrade waits for the arr to replace the file (default 3600)
"""
import os
import time

H = None  # the host module (plex_e2e), set by register()

PARITY, OFFLOAD_WORSE, BOTH_FAIL, CONTROL_WORSE = "parity", "offload-worse", "both-fail", "control-worse"
DEFAULT_POINTS = (0.5, 0.9, 0.1, 0.7, 0.3)
DAY = 86400
MARKER = "E2E PARITY SUBTITLE CUE"
ORPHAN_NOTE = "L replaced"
GONE_NOTE = "L gone: removed by the arr or the user"


# ---- pure logic -------------------------------------------------------------------------------

class Outcome:
    """One check on one title: whether it held, a short value for the report, a note (counts only)."""

    def __init__(self, ok, value=None, note=""):
        self.ok, self.value, self.note = bool(ok), value, note

    def __repr__(self):
        return f"Outcome({self.ok!r}, {self.value!r}, {self.note!r})"


def verdict(off, ctl, worse=None):
    """The A/B verdict of two Outcomes. `worse(off_value, ctl_value)` may call a pair of passing
    results unequal (the offloaded one is the worse); it is never asked when either failed."""
    if off.ok and ctl.ok:
        return OFFLOAD_WORSE if worse is not None and worse(off.value, ctl.value) else PARITY
    if off.ok:
        return CONTROL_WORSE
    return OFFLOAD_WORSE if ctl.ok else BOTH_FAIL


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


def parse_config(env, pick=None):
    """The scenarios' settings from the environment (a mapping) and pick.json (a dict or None)."""
    pick = pick if isinstance(pick, dict) else {}
    ctl = pick.get("control") if isinstance(pick.get("control"), dict) else {}
    role = env.get("E2E_ARR_ROLE") or "arrtest"
    arr = pick.get(role) if isinstance(pick.get(role), dict) else {}
    return {
        "control_rk": str(env.get("E2E_CONTROL_RK") or "").strip(),
        "control_id": str(ctl.get("id") or ""),
        "points": parse_points(env.get("E2E_SEEK_POINTS", "")),
        "tol_ms": min(max(_int(env.get("E2E_SEEK_TOL_MS"), 5000), 500), 60_000),
        "arr_enabled": env.get("E2E_ARR_LIFECYCLE") == "1",
        "arr_role": role,
        "arr_id": str(arr.get("id") or ""),
        "arr_disposable": arr.get("disposable") is True,
        "upgrade_wait_s": min(max(_int(env.get("E2E_ARR_UPGRADE_WAIT_S"), 3600), 60), 86400),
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


def safe_to_remove(path, created, lstat):
    """May the harness delete `path`? Only the one file it created itself: same path, a regular file
    (not a link), the same inode as when it was written, and small. `created` is {path, ino}; `lstat`
    the os.lstat result or None."""
    import stat
    if not created or lstat is None or path != created.get("path"):
        return False
    return stat.S_ISREG(lstat.st_mode) and lstat.st_ino == created.get("ino") and lstat.st_size <= 1 << 20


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


# ---- live scenarios ---------------------------------------------------------------------------

class Title:
    def __init__(self, label, rk, row=None):
        self.label, self.rk, self.row = label, str(rk), row


def _cfg():
    return parse_config(os.environ, _pick())


def _pick():
    try:
        import json
        return json.load(open("/state/sync-test/pick.json"))
    except (OSError, ValueError):
        return {}


def _meta(plex, rk):
    return H._meta(plex, rk)


def _pair(scn, need_player=True):
    """(plex, offload Title, control Title, cfg) or None after a SKIP/FAIL line."""
    s = H.setup(scn, need_player=need_player)
    if not s:
        return None
    plex, id, row = s
    cfg = _cfg()
    crk = cfg["control_rk"]
    if not crk and cfg["control_id"]:
        crow = H.row_of(cfg["control_id"])
        if crow and crow.get("state") != "whole":
            H.say("SKIP", scn, "the control row is not whole: a control must be a local file")
            return None
        crk = str((crow or {}).get("rating_key") or "")
    if not crk:
        H.say("SKIP", scn, "no control title: set E2E_CONTROL_RK (or a control entry in pick.json) to a local title "
              "of the same container and video codec as the try row")
        return None
    if not row.get("rating_key"):
        H.say("FAIL", scn, "the try row has no Plex rating key")
        return None
    if str(row["rating_key"]) == crk:
        H.say("FAIL", scn, "the control is the try row itself")
        return None
    om, cm = _meta(plex, row["rating_key"]), _meta(plex, crk)
    if not cm:
        H.say("FAIL", scn, "the control title is not in Plex")
        return None
    if not same_family(om, cm):
        H.say("SKIP", scn, f"the control is not the same family as the try row (offload {media_family(om)}, "
              f"control {media_family(cm)}): pick a control of the same container and video codec")
        return None
    return plex, Title("offload", row["rating_key"], row), Title("control", crk), cfg


def _begin(scn, plex, t):
    """Start a play of the title; the offloaded row through the harness's own start (near the end of the head)."""
    if t.row is not None:
        return H._begin(scn, plex, t.row) is not None
    st, _, _ = H.play(plex, t.rk, 60_000, H.server_url())
    ok = st == 200 and H.wait_session(plex, t.rk, 120) is not None
    H.say("INFO", scn, f"control play started: {'yes' if ok else 'NO'} (HTTP {st})")
    return ok


def _stop(plex):
    H._stop_and_wait(plex)


def _report(scn, off, ctl, worse=None):
    for name, (a, b, v) in compare_all(off, ctl, worse).items():
        H.say("PASS" if v == PARITY else "FAIL", scn, side_by_side(name, a, b, v))


def _run_pair(scn, fn, worse=None, need_player=True):
    p = _pair(scn, need_player)
    if not p:
        return
    plex, off, ctl, cfg = p
    t0, ev0 = time.time(), H.events_size()
    res = {}
    for t in (off, ctl):
        try:
            res[t.label] = fn(plex, t, cfg)
        finally:
            if need_player:
                _stop(plex)
        if res[t.label] is None:  # the function said SKIP itself
            return
    _report(scn, res["offload"], res["control"], worse)
    H._end(scn, off.row["id"], t0, ev0)


def _poll(fn, timeout, gap=3):
    end = time.time() + timeout
    while True:
        v = fn()
        if v or time.time() >= end:
            return v
        time.sleep(gap)


# -- parity-watched

def _state(plex, rk):
    md = _meta(plex, rk)
    return H._int(md.get("viewCount")), H._int(md.get("viewOffset"))


def _mark(plex, path, rk):
    return plex.call("GET", path, {"key": rk, "identifier": H.PROVIDER})[0]


def _listed(plex, rk, path):
    return str(rk) in ids_in_container(plex.mc(path))


def _watched(plex, t, cfg):
    out, rk = {}, t.rk
    count0, off0 = _state(plex, rk)
    _mark(plex, "/:/unscrobble", rk)
    time.sleep(2)
    try:
        if not _begin("parity-watched", plex, t):
            return {"play": Outcome(False, note="no session")}
        if not H.wait_advancing(plex, rk, H._wait_s()):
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
        _mark(plex, "/:/unscrobble", rk)
        c = _poll(lambda: _state(plex, rk)[0] == 0, 20)
        out["mark unwatched"] = Outcome(bool(c), note="view count back to 0")
    finally:  # put the state found at the start back
        if count0 > 0:
            _mark(plex, "/:/scrobble", rk)
        elif off0 > 0:
            plex.call("GET", "/:/progress", {"key": rk, "identifier": H.PROVIDER, "time": off0, "state": "stopped"})
    return out


def sc_parity_watched():
    """Watched state and On Deck, offloaded row against the control. Changes the watched state of both titles
    for the token's account; the state found is put back."""
    _run_pair("parity-watched", _watched)


# -- parity-audio

def _audio(plex, t, cfg):
    scn, rk = "parity-audio", t.rk
    pid, audio, subs = H._streams(plex, rk)
    if len(audio) < 2:
        H.say("SKIP", scn, f"the {t.label} title has {len(audio)} audio track(s); a title with two or more is needed")
        return None
    a0 = H._selected(audio)
    other = next(str(x.get("id")) for x in audio if str(x.get("id")) != a0)
    out = {}
    if not _begin(scn, plex, t):
        return {"play": Outcome(False, note="no session")}
    try:
        before = H.my_session(plex)
        t_cmd = time.time()
        st = H.player_cmd(plex, "/player/playback/setStreams", {"audioStreamID": other, "type": "video"})
        out["accepted"] = Outcome(st == 200, f"HTTP {st}")
        now = _poll(lambda: H._selected(H._streams(plex, rk)[1]) == other, 30)
        out["server shows new track"] = Outcome(bool(now))
        w = H.wait_advancing(plex, rk, H._wait_s())
        out["play goes on"] = Outcome(w is not None, f"{int(w)}s" if w is not None else "")
        after = H.my_session(plex)
        if before and after:
            ok, err = within_tolerance(before["vo"], after["vo"], (time.time() - t_cmd) * 1000, cfg["tol_ms"])
            out["position kept"] = Outcome(ok, f"error {err // 1000}s")
    finally:
        if pid and a0 != "0":
            plex.call("PUT", f"/library/parts/{pid}", {"audioStreamID": a0, "allParts": 1})
    return out


def sc_parity_audio():
    """Audio track switch on a multi-audio title, against the control. The selection found is put back."""
    _run_pair("parity-audio", _audio)


# -- parity-subtitle

def _disk_dir(plex, t):
    """The folder Plex scans for the title's sidecar files, on this host (beside the library link), or None."""
    mods = H._offload_mods()
    if not mods:
        return None
    paths = mods[0]
    pairs = paths.parse_path_map(os.environ.get("TIERING_PATH_MAP"))
    src = (t.row or {}).get("lib_path") or ((H._part(_meta(plex, t.rk)) or {}).get("file") or "")
    d = paths.disk_paths(src, pairs) if src else []
    return d[0] if len(d) == 1 else None


def _ext_subs(plex, rk):
    pid, _, subs = H._streams(plex, rk)
    return pid, [x for x in subs if x.get("index") is None and x.get("key")]


def _subtitle(plex, t, cfg):
    scn, rk = "parity-subtitle", t.rk
    media = _disk_dir(plex, t)
    if not media:
        H.say("SKIP", scn, f"the {t.label} title's library path is not visible on this host")
        return None
    srt = sidecar_path(media)
    if os.path.lexists(srt):
        H.say("SKIP", scn, f"a subtitle already sits beside the {t.label} title; nothing is overwritten")
        return None
    pid, ext0 = _ext_subs(plex, rk)
    _, _, subs = H._streams(plex, rk)
    s0 = H._selected(subs)
    known = {str(x.get("id")) for x in ext0}
    dur = H._int(_meta(plex, rk).get("duration"))
    created, out = None, {}
    try:
        fd = os.open(srt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "w") as f:
            f.write(make_srt(dur or 7_200_000))
        created = {"path": srt, "ino": os.lstat(srt).st_ino}
        sec = _meta(plex, rk).get("librarySectionID")
        if sec:
            plex.call("GET", f"/library/sections/{sec}/refresh", {"path": os.path.dirname(srt)})
        plex.call("PUT", f"/library/metadata/{rk}/refresh")
        new = _poll(lambda: [x for x in _ext_subs(plex, rk)[1] if str(x.get("id")) not in known], 90)
        out["picked up"] = Outcome(bool(new), note="new external stream listed after the refresh")
        if not new:
            return out
        sid = str(new[0].get("id"))
        st = plex.call("PUT", f"/library/parts/{pid}", {"subtitleStreamID": sid, "allParts": 1})[0]
        out["part PUT"] = Outcome(st == 200, f"HTTP {st}")
        sel = _poll(lambda: H._selected(H._streams(plex, rk)[2]) == sid, 20)
        out["selected"] = Outcome(bool(sel))
        code, body = plex.raw(new[0]["key"], limit=4 << 20)
        out["renders"] = Outcome(code == 200 and MARKER.encode() in body, f"HTTP {code}, {len(body)} bytes")
        if _begin(scn, plex, t):
            H.player_cmd(plex, "/player/playback/setStreams", {"subtitleStreamID": sid, "type": "video"})
            out["play goes on with it"] = Outcome(H.wait_advancing(plex, rk, H._wait_s()) is not None)
    finally:
        _stop(plex)
        try:
            ls = os.lstat(srt)
        except OSError:
            ls = None
        if safe_to_remove(srt, created, ls):
            os.unlink(srt)
        if pid:
            plex.call("PUT", f"/library/parts/{pid}", {"subtitleStreamID": s0, "allParts": 1})
        if created:
            sec = _meta(plex, rk).get("librarySectionID")
            if sec:
                plex.call("GET", f"/library/sections/{sec}/refresh", {"path": os.path.dirname(srt)})
            plex.call("PUT", f"/library/metadata/{rk}/refresh")
            gone = _poll(lambda: not [x for x in _ext_subs(plex, rk)[1] if str(x.get("id")) not in known], 90)
            out["removed"] = Outcome(bool(gone) and not os.path.lexists(srt), note="file deleted, stream gone after refresh")
    return out


def sc_parity_subtitle():
    """An external .srt placed beside the library link after the offload, then removed. Writes and deletes one
    small file this scenario created (never an existing one); the subtitle selection found is put back."""
    _run_pair("parity-subtitle", _subtitle)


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
    scn, rk = "parity-seek", t.rk
    dur = H._int(_meta(plex, rk).get("duration"))
    if dur < 600_000:
        H.say("SKIP", scn, f"the {t.label} title is shorter than 10 minutes")
        return None
    out = {}
    if not _begin(scn, plex, t):
        return {"play": Outcome(False, note="no session")}
    for i, f in enumerate(cfg["points"], 1):
        target = int(dur * f)
        got = _seek_point(plex, rk, target, H._wait_s())
        if got is None:
            out[f"point {i} ({int(f * 100)}%)"] = Outcome(False, note="session lost")
            break
        ok, err = within_tolerance(target, got[0], got[1], cfg["tol_ms"])
        out[f"point {i} ({int(f * 100)}%)"] = Outcome(ok, f"off by {err // 1000}s", f"target {target // 1000}s, "
                                                      f"reported {got[0] // 1000}s")
    return out


def sc_parity_seek():
    """Target against reported position at each point, within E2E_SEEK_TOL_MS, offloaded row against the control."""
    _run_pair("parity-seek", _seek)


# -- arr lifecycle

def _arr_row(scn):
    """(plex, row, client, movie id, cfg) of the disposable test row, or None after a SKIP line."""
    cfg = _cfg()
    if not cfg["arr_enabled"]:
        H.say("SKIP", scn, "off by default: it changes or removes a real file; set E2E_ARR_LIFECYCLE=1 to run it")
        return None
    if not cfg["arr_id"] or not cfg["arr_disposable"]:
        H.say("SKIP", scn, f"pick.json has no '{cfg['arr_role']}' entry with an id and \"disposable\": true")
        return None
    row = H.row_of(cfg["arr_id"])
    if not row or row["state"] != "offloaded":
        H.say("SKIP", scn, f"the test row is {(row or {}).get('state', 'missing')}, not offloaded")
        return None
    hit = H._arr_of(row)
    if not hit:
        H.say("SKIP", scn, "no Radarr movie holds the test row's file")
        return None
    return H.Plex(), row, hit[0], hit[1], cfg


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


def sc_arr_rename():
    """Rename through the arr, only when the arr itself lists a pending rename. Cannot be undone through the arr."""
    s = _arr_row("arr-rename")
    if not s:
        return
    plex, row, c, mid, cfg = s
    try:
        props = c.get("/api/v3/rename", movieId=mid) or []
    except Exception as ex:
        H.say("FAIL", "arr-rename", f"the arr could not be read ({type(ex).__name__})")
        return
    if not props:
        H.say("SKIP", "arr-rename", "the arr lists no pending rename for the test row (change its naming format first)")
        return
    before = dict(_snapshot(row["id"]), t=time.time())
    fid0, path0, _ = H._arr_file(c, mid)
    st = H._arr_command(c, {"name": "RenameFiles", "movieId": mid, "files": [p.get("movieFileId") for p in props]})
    H.check("arr-rename", st == "completed", f"RenameFiles ended: {st}")
    _, path1, _ = H._arr_file(c, mid)
    H.check("arr-rename", path1 != path0, "the arr now lists the file under a new path")
    time.sleep(60)
    _lifecycle_verdict("arr-rename", "rename", before, row["id"])


def sc_arr_upgrade():
    """Ask the arr to search for a better release and wait for it to replace the file (one real download)."""
    s = _arr_row("arr-upgrade")
    if not s:
        return
    plex, row, c, mid, cfg = s
    before = dict(_snapshot(row["id"]), t=time.time())
    fid0 = H._arr_file(c, mid)[0]
    st = H._arr_command(c, {"name": "MoviesSearch", "movieIds": [mid]})
    H.say("INFO", "arr-upgrade", f"MoviesSearch ended: {st}")
    fid1 = _poll(lambda: (lambda f: f if f and f != fid0 else None)(H._arr_file(c, mid)[0]), cfg["upgrade_wait_s"], gap=30)
    if not fid1:
        H.say("SKIP", "arr-upgrade", f"the arr did not replace the file within {cfg['upgrade_wait_s']} s "
              "(no better release, or the cutoff is met): nothing was changed")
        return
    _lifecycle_verdict("arr-upgrade", "upgrade", before, row["id"], wait_s=900,
                       want=lambda s: s["state"] == "failed")
    snap = _snapshot(row["id"]) or {}
    exp = orphan_expectation(snap.get("state"), snap.get("note"), snap.get("updated_ts"), time.time(), _grace_days())
    H.check("arr-upgrade", exp == "keep", f"the row is inside the orphan grace ({exp}); rerun arr-orphans after "
            f"{_grace_days()} days to see the cleanup")


def sc_arr_delete():
    """Delete the test item through Plex (removes the library link, never the stub). Cannot be undone."""
    s = _arr_row("arr-delete")
    if not s:
        return
    plex, row, c, mid, cfg = s
    snap = _snapshot(row["id"])
    if not delete_is_safe(snap):
        H.say("SKIP", "arr-delete", f"not safe to delete: state {snap['state']}, link {snap['link']}, "
              f"{snap['real_local']} real local file(s) at the library path")
        return
    before = dict(snap, t=time.time())
    st = plex.call("DELETE", f"/library/metadata/{row['rating_key']}")[0]
    if st not in (200, 204):
        H.say("SKIP", "arr-delete", f"Plex refused the delete (HTTP {st}); media deletion may be off in its settings")
        return
    gone = _poll(lambda: plex.call("GET", f"/library/metadata/{row['rating_key']}")[0] == 404, 60)
    H.check("arr-delete", bool(gone), "Plex dropped the item")
    time.sleep(60)
    _lifecycle_verdict("arr-delete", "delete", before, row["id"])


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


SCENARIOS = {"parity-watched": sc_parity_watched, "parity-audio": sc_parity_audio,
             "parity-subtitle": sc_parity_subtitle, "parity-seek": sc_parity_seek,
             "arr-rename": sc_arr_rename, "arr-upgrade": sc_arr_upgrade, "arr-delete": sc_arr_delete,
             "arr-orphans": sc_arr_orphans}


def register(host, scen):
    """Called by plex_e2e: keep the host's helpers and add the scenarios to its table."""
    global H
    H = host
    scen.update(SCENARIOS)
