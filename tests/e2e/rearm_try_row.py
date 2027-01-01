"""Re-arm the try row: retire the one a scenario consumed and pick a new one. A reusable step.

Runs INSIDE the tiering container:

    docker exec -i -e REARM_APPLY=1 tiering python3 -I - < rearm_try_row.py

A play, a sync or a transcode makes the try row whole again, and it stays whole for the idle
window. This step then swaps it for a fresh one. It does not offload anything itself: the runner
qualifies and demotes the new row in its own nightly window.

What it changes, only with REARM_APPLY=1, and how each is put back:
  * /state/sync-test/pick.json: the old "try" entry moves to "dead", the new one becomes "try".
    A copy pick.json.bak-<stamp> is written first; copy it back to undo.
  * the allowlist file TIERING_ONLY_PATHS points at (@file): the old try row's path leaves, the
    new one's enters. One test row out, one in; the list never grows. A copy <file>.bak-<stamp>
    is written first; copy it back to undo.
Nothing else is written: no library file, no state DB row, no indexer budget file (searches use a
private copy of the runner's budget state).

The try row is the one pick.json names, or the row a live substitute put in its place (the chain of
`restore_done` events is followed to its newest row).

When it writes nothing: the try row is still offloaded or busy (it is still armed), it waits for its
first demote and Plex shows no play of it, it is failed (put that right by hand first), no candidate
passes, or the allowlist would grow. A whole try row that was played before its first demote is
retired like a consumed one: the runner keeps a played row whole for the idle window. Without
REARM_APPLY=1 it stops before the first search and prints what it would do; with
REARM_VERDICT_ONLY=1 it stops after the line `old try row verdict: retire|keep|abort|none`.

Usenet use, at most: REARM_MAX_SEARCH indexer searches (default 6), REARM_MAX_GRAB NZB grabs
(default 3), about 300 article STAT checks per grab. No article is downloaded. The candidate's
local file is read once for a run of zeros (a damaged download), with its atime put back.

Output follows plex_e2e.py: `PASS|FAIL|SKIP|INFO rearm <text>` carry counts and states only;
`DETAIL` lines hold ids and titles and go to syslog. Last line: `REARM picked=N searches=N grabs=N`.
"""
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime

DAY, GB = 86400.0, 10**9
SAMPLE = 300
PICK = "/state/sync-test/pick.json"
ZR = b"\0" * (64 << 10)
SCENE = re.compile(r"^[A-Za-z0-9'&+,!-]+(\.[A-Za-z0-9'&+,!-]+)*\.(19|20)\d\d\..*(720p|1080p|2160p).*-[A-Za-z0-9]+$")


def say(kind, text):
    print(f"{kind} rearm {text}", flush=True)


def detail(text):
    print(f"DETAIL rearm: {text}", flush=True)


def done(picked, searches, grabs, code=0):
    print(f"REARM picked={picked} searches={searches} grabs={grabs}", flush=True)
    return code


def num(k, d):
    try:
        return float(os.environ.get(k) or d)
    except ValueError:
        return float(d)


def zero_hole(path):
    """Offset of the first 64 KiB run of zeros in the file, or None. A download that zero-filled a
    lost article leaves one; video data never holds one. The atime is put back."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOATIME", 0))
    except PermissionError:
        fd = os.open(path, os.O_RDONLY)
    st0 = os.fstat(fd)
    prev, off = b"", 0
    try:
        while True:
            b = os.read(fd, 16 << 20)
            if not b:
                return None
            buf = prev + b
            i = buf.find(ZR)
            if i >= 0:
                return off - len(prev) + i
            prev = buf[-(len(ZR) - 1):]
            off += len(b)
    finally:
        os.close(fd)
        try:
            os.utime(path, ns=(st0.st_atime_ns, st0.st_mtime_ns))
        except OSError:
            pass


def sample_ids(nzb):
    """(message ids to STAT: every file's first segment plus an even sample, segments, files)."""
    firsts, alls = [], []
    for f in ET.fromstring(nzb).iter():
        if f.tag.rsplit("}", 1)[-1] != "file":
            continue
        segs = []
        for s in f.iter():
            if s.tag.rsplit("}", 1)[-1] == "segment" and (s.text or "").strip():
                try:
                    n = int(s.get("number") or 0)
                except ValueError:
                    n = 0
                segs.append((n, s.text.strip()))
        segs.sort()
        if segs:
            firsts.append(segs[0][1])
        alls += [x for _, x in segs]
    step = max(1, len(alls) // SAMPLE)
    return list(dict.fromkeys(firsts + alls[::step])), len(alls), len(firsts)


def newest_try(db, old):
    """(the try entry as it is now, substitutes that took its place). A live substitute retires a
    row (it stays as `failed`, its file renamed) and makes a new row for the same library file, so
    the entry pick.json names is followed to the last row of that chain."""
    cur, seen = dict(old), {old.get("id")}
    while len(seen) < 20:
        nid = ""
        for (d,) in db.execute("SELECT detail FROM events WHERE id=? AND kind='restore_done' ORDER BY seq DESC", (cur.get("id"),)):
            try:
                nid = str((json.loads(d) or {}).get("substitute") or "")
            except (ValueError, AttributeError):
                nid = ""
            if nid:
                break
        r = db.execute("SELECT id, lib_path FROM files WHERE id=?", (nid,)).fetchone() if nid and nid not in seen else None
        if r is None:
            break
        seen.add(nid)
        cur = {**cur, "id": r["id"], "lib_path": r["lib_path"]}
    return cur, len(seen) - 1


def old_try_verdict(db, old):
    """retire | keep:<why> | abort:<why> | wait:<why> for the try row pick.json names now. `wait` is a whole row
    that was never offloaded: the caller keeps it, unless Plex shows a play of it (then it is retired)."""
    r = db.execute("SELECT state FROM files WHERE id=?", (old.get("id"),)).fetchone()
    if r is None:
        return "retire"  # its row is gone (replaced by a substitute or an upgrade): nothing left to arm
    state = r["state"]
    if state == "failed":
        return "abort:the try row is failed; restore it or clear it by hand first"
    if state != "whole":
        return f"keep:the try row is {state}; it is still armed (or busy)"
    kinds = [k for (k,) in db.execute("SELECT kind FROM events WHERE id=? ORDER BY seq", (old.get("id"),))]
    if "offloaded" in kinds:
        return "retire"  # it was offloaded and is whole again: a scenario consumed it
    ev = db.execute("SELECT detail FROM events WHERE id=? AND kind='qualify_failed' ORDER BY ts DESC LIMIT 1",
                    (old.get("id"),)).fetchone()
    try:
        reasons = set((json.loads(ev[0]) if ev else {}).get("reasons") or [])
    except ValueError:
        reasons = set()
    if reasons & {"hash_mismatch", "local_damaged"}:
        return "retire"  # it can never qualify
    return "wait:the try row is whole and waits for its first demote in the nightly window"


def main():
    sys.path.insert(0, "/app")
    from offload import newznab as N, nntp_stat as S, paths, plex_watch as pw, qualify as Q, register, runner as R
    from offload.redownload import Arrs

    e, now = os.environ, time.time()
    apply = e.get("REARM_APPLY") == "1"
    max_search, max_grab = int(num("REARM_MAX_SEARCH", 6)), int(num("REARM_MAX_GRAB", 3))
    cfg = R.Config.from_env()
    never_secs = {s.strip().lower() for s in (e.get("TIERING_NEVER_SECTIONS", "Adult")).split(",") if s.strip()}
    min_play, maxkbps = num("TIERING_MIN_PLAY_S", 1800), num("TIERING_MAX_STREAM_KBPS", 0)
    cap = num("TIERING_DEMOTE_GB_PER_NIGHT", 200) * GB
    lo, hi = 3 * GB, 40 * GB
    idle_s, new_s = num("TIERING_IDLE_DAYS", 60) * DAY, max(num("TIERING_NEW_DAYS", 30), 30.0) * DAY

    spec = (e.get("TIERING_ONLY_PATHS") or "").strip()
    allow = spec[1:].strip() if spec.startswith("@") else ""
    if not allow or not os.path.isfile(allow) or not os.access(allow, os.W_OK):
        say("FAIL", "the allowlist is not an @file this container can write; nothing written")
        return done(0, 0, 0, 1)
    if apply and e.get("TIERING_APPLY") != "1":
        say("FAIL", "TIERING_APPLY is not 1 in the container; nothing written")
        return done(0, 0, 0, 1)
    try:
        pick = json.load(open(PICK))
    except (OSError, ValueError):
        pick = {}
    db = sqlite3.connect(f"file:{cfg.db}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row

    named = pick.get("try") if isinstance(pick.get("try"), dict) else None
    old, subs = newest_try(db, named) if named else (None, 0)
    retired = waiting = None
    if old:
        if subs:
            say("INFO", f"substitutes that took the try row's place: {subs}; the verdict is about the newest row")
        verdict = old_try_verdict(db, old)
        if verdict.startswith("keep:"):
            say("SKIP", f"old try row verdict: keep ({verdict[5:]}); nothing written")
            return done(0, 0, 0)
        if verdict.startswith("abort:"):
            say("FAIL", f"old try row verdict: abort ({verdict[6:]}); nothing written")
            return done(0, 0, 0, 1)
        if verdict.startswith("wait:"):
            waiting = verdict[5:]
        else:
            retired = old
            say("INFO", "old try row verdict: retire (it was consumed, or it can never qualify)")
    else:
        say("INFO", "old try row verdict: none (pick.json names no try row; one will be picked)")

    try:
        own = {str(k): float(ts or 0) for (k, ts) in db.execute("SELECT rating_key, last_ts FROM last_plays")}
    except sqlite3.Error:
        own = {}
    try:
        items = pw.library_items()
        hist = pw.play_history(0)
        busy = {str(x.get("ratingKey")) for x in list(pw.in_progress()) + list(pw.on_deck()) + list(pw.sessions())}
    except Exception as ex:
        say("FAIL", f"Plex read failed ({type(ex).__name__}); nothing written")
        return done(0, 0, 0, 1)
    ever = {str(h.get("ratingKey")) for h in hist} | set(own)
    recent = {str(h.get("ratingKey")) for h in hist if float(h.get("viewedAt") or 0) > now - idle_s}
    recent |= {k for k, ts in own.items() if ts > now - idle_s}
    by_rk = {str(it["ratingKey"]): it for it in items if it.get("ratingKey") is not None}
    if waiting is not None:
        # A play (history, in progress, on deck, a session) keeps a row whole for the idle window, exactly as the
        # runner's hot set sees it: a try row played before its first demote will not be demoted, so it is used up.
        r = db.execute("SELECT rating_key FROM files WHERE id=?", (old.get("id"),)).fetchone()
        rk = str(r["rating_key"]) if r is not None and r["rating_key"] is not None else ""
        if rk and (rk in busy or rk in recent):
            retired = old
            say("INFO", "old try row verdict: retire (it was played before its first demote; a played row stays whole "
                "for the idle window)")
        else:
            say("SKIP", f"old try row verdict: keep ({waiting}); nothing written")
            return done(0, 0, 0)
    if e.get("REARM_VERDICT_ONLY") == "1":
        say("SKIP", "REARM_VERDICT_ONLY is 1: stopped after the verdict; nothing written")
        return done(0, 0, 0)

    prov = S.ProviderCfg.from_env("primary")
    radarrs, _ = register.clients_from_env()
    if prov is None or not radarrs:
        say("FAIL", f"missing in the container: {'the primary NNTP provider' if prov is None else 'a Radarr client'}; nothing written")
        return done(0, 0, 0, 1)
    arrs = Arrs(radarrs, [], paths.parse_path_map(e.get("TIERING_ARR_PATH_MAP")), paths.parse_path_map(e.get("TIERING_PATH_MAP")))

    eras = ""
    try:
        eras = json.load(open("/state/eras-test/status.json")).get("lib_path") or ""
    except (OSError, ValueError):
        pass
    dead = pick.get("dead") if isinstance(pick.get("dead"), list) else []
    taken = {v.get("id") for v in pick.values() if isinstance(v, dict)} | {d.get("id") for d in dead if isinstance(d, dict)}
    taken |= {old.get("id")} if old else set()
    lines = open(allow).read().splitlines()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    have0 = {x.strip() for x in lines if x.strip() and not x.lstrip().startswith("#")}
    if retired:
        # the path pick.json names and the newest row's (a substitute with another extension has another path)
        out = {retired.get("lib_path"), named.get("lib_path")} - {None, ""}
        gone = [x for x in lines if x.strip() in out]
        lines = [x for x in lines if x.strip() not in out] + [f"# e2e re-arm {stamp}: retired a consumed try row"]
        say("INFO", f"old try row's path in the allowlist: {len(gone)} line(s), to be removed")
    have = {x.strip() for x in lines if x.strip() and not x.lstrip().startswith("#")}

    cols = ("id, lib_path, size, state, rating_key, kind, is4k, play_ms, nzb_path, release_name, "
            "title, year, imdb_id, tvdb_id, season, episode")
    rows = [dict(r) for r in db.execute(f"SELECT {cols} FROM files WHERE state='whole'")]
    held = 0
    lost = pick.get("lost")
    if isinstance(lost, dict):
        r = db.execute("SELECT size, state FROM files WHERE id=?", (lost.get("id"),)).fetchone()
        if r is not None and r["state"] in ("whole", "offloading"):
            held += r["size"] or 0

    by_path, grabs_by_movie = {}, {}
    try:
        for c in arrs.radarrs:
            for m in c.get("/api/v3/movie") or []:
                f = m.get("movieFile") if isinstance(m, dict) else None
                if f and f.get("path"):
                    by_path[arrs._local(f["path"])] = (c, m)
            page = 1
            while page <= 60:  # every Usenet grab this Radarr remembers: (client, movie id) -> [(clean title, epoch)]
                res = c.get("/api/v3/history", page=page, pageSize=1000, eventType=1, sortKey="date", sortDirection="descending")
                recs = (res.get("records") or []) if isinstance(res, dict) else []
                for h in recs:
                    d = h.get("data") or {}
                    proto = str(d.get("protocol") or "").lower()
                    if proto in ("2", "torrent") or d.get("torrentInfoHash") or not (proto in ("1", "usenet") or d.get("nzbInfoUrl")):
                        continue
                    try:
                        ts = datetime.fromisoformat(str(h.get("date")).replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        ts = 1.0
                    grabs_by_movie.setdefault((id(c), h.get("movieId")), []).append((Q._clean(h.get("sourceTitle") or ""), ts))
                if len(recs) < 1000:
                    break
                page += 1
    except register.ArrError as ex:
        say("FAIL", f"Radarr read failed ({type(ex).__name__}); nothing written")
        return done(0, 0, 0, 1)

    def why_not(r):
        """(None, sort key, play ms, grab epoch) for a candidate, else (reason, ...)."""
        size, rk = r["size"] or 0, str(r["rating_key"]) if r["rating_key"] is not None else ""
        it = by_rk.get(rk)
        if not (lo <= size <= hi):
            return "size outside 3-40 GB", None, 0, 0
        if it is None or it.get("type") != "movie":
            return "no Plex movie item", None, 0, 0
        if str(it.get("section") or "").strip().lower() in never_secs or r["is4k"]:
            return "never-section or 4K", None, 0, 0
        if r["lib_path"] == eras or r["lib_path"] in have or r["lib_path"] in have0 or r["id"] in taken:
            return "already a test row (or retired)", None, 0, 0
        if not (r["release_name"] or "").strip() or r["nzb_path"]:
            return "no release name, or already has an archived NZB", None, 0, 0
        if rk in busy or rk in recent:
            return "in progress, on deck, playing or played inside the idle window", None, 0, 0
        added = float(it.get("addedAt") or 0)
        if not added or added + new_s > now:
            return "added inside the new-item window (or no date)", None, 0, 0
        ms = r["play_ms"] or max((it.get("durations") or {}).values() or [0])
        if not ms or ms < min_play * 1000:
            return "under the play-time floor", None, 0, 0
        if maxkbps > 0 and it.get("bitrate") and float(it["bitrate"]) > maxkbps:
            return "over the bitrate cap", None, 0, 0
        d = paths.disk_paths(r["lib_path"], cfg.path_map)
        try:
            st = os.stat(d[0]) if len(d) == 1 else None
        except OSError:
            st = None
        if st is None or st.st_nlink != 1 or st.st_size != size:
            return "not exactly one plain disk copy of the row's size", None, 0, 0
        cm = by_path.get(r["lib_path"])
        if cm is None:
            return "no Radarr movie holds it", None, 0, 0
        name = Q.release_name_of(r)
        want = Q._clean(name)
        ts = max((t for title, t in grabs_by_movie.get((id(cm[0]), cm[1].get("id")), ()) if title == want), default=0)
        watched = 1 if rk in ever else 0
        if ts:
            return None, (0, watched, -ts), ms, ts
        if SCENE.match((name or "").strip()):
            return None, (1, watched, -int(r["year"] or 0)), ms, 0
        return "not a Usenet grab and not a scene-style release name", None, 0, 0

    why, cands = {}, []
    for r in rows:
        reason, key, ms, ts = why_not(r)
        if reason:
            why[reason] = why.get(reason, 0) + 1
        else:
            cands.append((key, r, ms, ts))
    cands.sort(key=lambda c: c[0])
    say("INFO", f"rows whole: {len(rows)}; candidates: {len(cands)} ({sum(1 for c in cands if c[0][0] == 0)} Usenet grabs of "
        f"the exact release, {sum(1 for c in cands if c[0][1] == 0)} never watched)")
    for k, v in sorted(why.items(), key=lambda kv: -kv[1]):
        say("INFO", f"skipped, {k}: {v}")
    if not apply:
        say("SKIP", f"REARM_APPLY is not 1: stopped before the first search (it would run up to {max_search} searches and "
            f"{max_grab} grabs over {len(cands)} candidates); nothing written")
        return done(0, 0, 0)
    if not cands:
        say("FAIL", "no candidate; nothing written")
        return done(0, 0, 0, 1)

    src = e.get("TIERING_NEWZNAB_STATE") or os.path.join(os.path.dirname(os.path.abspath(cfg.db)), "newznab_state.json")
    tmp_state = "/tmp/newznab_state-rearm.json"
    try:
        shutil.copyfile(src, tmp_state)  # the runner's budgets as they are; the real file is never written here
    except OSError:
        pass
    client = N.NewznabClient(N.load_indexers(e.get("NEWZNAB_INDEXERS", "")), state_path=tmp_state)
    client._store = N.NzbStore(src)  # the real list of downloaded NZBs and the real store: a copy would hide a repeat
    pool = S.NntpPool(prov)
    searches = grabs = 0
    new = None
    try:
        for _, r, ms, ts in cands:
            if new or searches >= max_search or grabs >= max_grab:
                break
            if held + r["size"] > cap - 2 * GB:
                continue
            searches += 1
            label = f"search {searches}: {r['size'] / GB:.1f} GB, {ms / 60000:.0f} min, " \
                    f"{'grabbed %.0f d ago' % ((now - ts) / DAY) if ts else 'scene name'}"
            detail(f"search {searches}: id={r['id']} {r['title']} ({r['year']})")
            try:
                found = list(Q._search(client, Q.identity(r)))
            except Exception as ex:
                say("INFO", f"{label}: search failed ({type(ex).__name__})")
                continue
            name = Q.release_name_of(r)
            exact = list(Q._find_exact(found, name))
            others = [x for x in found if Q._clean(x.title) != Q._clean(name) and (x.resolution or 0) >= 1080]
            note = f"{len(found)} results, exact {len(exact)}, other >=1080p {len(others)}"
            if not (exact and others):
                say("INFO", f"{label}: {note}: no")
                continue
            nzb, how = None, "no exact listing"
            for rel in exact[:2]:
                if grabs >= max_grab:
                    how = "grab limit reached"
                    break
                grabs += 1
                try:
                    nzb = client.fetch_nzb(rel)
                    break
                except N.NewznabError as ex:
                    how = f"grab failed ({type(ex).__name__})"
            ids, total, files = sample_ids(nzb) if nzb is not None else ([], 0, 0)
            if not ids:
                say("INFO", f"{label}: {note}: {how if nzb is None else 'NZB has no segments'}: no")
                continue
            res = S.check_ids(iter(ids), pool)
            if res["missing"]:
                say("INFO", f"{label}: {note}: {files} files, {total} segments, sampled {res['total']}, missing {res['missing']}: no")
                continue
            t0 = time.time()
            hole = zero_hole(paths.disk_paths(r["lib_path"], cfg.path_map)[0])
            say("INFO", f"{label}: {note}: sampled {res['total']} of {total} segments, none missing; local file scanned in "
                f"{time.time() - t0:.0f} s: {'a zeroed hole, no' if hole is not None else 'no zeroed hole: picked'}")
            if hole is None:
                new = {"id": r["id"], "lib_path": r["lib_path"], "title": r["title"], "year": r["year"],
                       "size": r["size"], "rating_key": r["rating_key"], "play_ms": ms}
    except S.NntpUnavailable as ex:
        say("FAIL", f"the provider could not be asked ({ex.kind}); nothing written")
        return done(0, searches, grabs, 1)
    finally:
        pool.close()

    if new is None:
        say("FAIL", "no candidate passed; nothing written" + (" (the consumed try row stays named as it is)" if retired else ""))
        return done(0, searches, grabs, 1)
    lines = lines + [f"# e2e re-arm {stamp}: try row (STAT-checked, no zeroed hole in the local file)", new["lib_path"]]
    after = {x.strip() for x in lines if x.strip() and not x.lstrip().startswith("#")}
    if len(after) > len(have0) + (0 if retired else 1):
        say("FAIL", f"the allowlist would grow from {len(have0)} to {len(after)} path(s) (the old try row's path is not in "
            "it); nothing written")
        return done(0, searches, grabs, 1)
    if retired:
        if not isinstance(pick.get("dead"), list):
            pick["dead"] = []
        pick["dead"].append({"id": retired.get("id"), "role": "try", "why": "consumed by an e2e scenario", "ts": now})
        if named.get("id") != retired.get("id"):  # the row a substitute retired: never picked again either
            pick["dead"].append({"id": named.get("id"), "role": "try", "why": "replaced by a substitute", "ts": now})
        detail(f"retired try row: id={retired.get('id')}")
    pick["try"] = new
    pick["ts_rearm"] = now
    detail(f"new try row: id={new['id']} {new['title']} ({new['year']}) {new['size'] / GB:.1f} GB")
    shutil.copyfile(allow, f"{allow}.bak-{stamp}")
    with open(allow + ".tmp-rearm", "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(allow + ".tmp-rearm", allow)
    if os.path.exists(PICK):
        shutil.copyfile(PICK, f"{PICK}.bak-{stamp}")
    with open(PICK + ".tmp-rearm", "w") as f:
        json.dump(pick, f, indent=1)
    os.replace(PICK + ".tmp-rearm", PICK)
    say("PASS", f"allowlist: {len(have0)} path(s) before, {len(after)} now ({'one test row out, one in' if retired else 'one test row in'})")
    say("PASS", f"new try row picked ({new['size'] / GB:.1f} GB); the runner offloads it in its nightly window")
    return done(1, searches, grabs)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as ex:  # a crash must not put a title, a path or a URL on the result lines
        say("FAIL", f"harness error: {type(ex).__name__} (the message is on the DETAIL line); check pick.json and the "
            "allowlist against their newest .bak copies before a new run")
        detail(f"error: {str(ex)[:300]}")
        sys.exit(done(0, 0, 0, 1))
