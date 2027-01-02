"""A ranked list of backups per offloaded file: other uploads of the same title that can stand in
for the file's own when its articles are gone (substitute.choose and the live stitch read it in
order before they ask an indexer).

Kept in the state database, kv ``backups:<row id>`` = {"list": [entry, ...], "dead": [archive path, ...]}.
An entry: ``nzb`` (the archived NZB), ``hash`` (qualify.content_key: identifies the upload),
``seen`` (when the nightly check last found every article on every provider), ``proven`` (None, or
what ``substitute.prove_backup`` stored: ok, ts, facts, spots, why) and ``diff`` (what differs from
the original: title, resolution, bytes: the NZB's media bytes). ``dead`` keeps the archives of uploads that died or failed for good,
so a search never takes them again.

Inside one proof tier the entry closest to the original comes first (``closeness``): the first entry is
what the live rebuild, a page-open swap and the night swap take. A write is one atomic read-modify-write
of the row's record (``update``), so two threads never lose each other's change.

``rows.nzb_path2`` is always the first entry: qualify still fills it, and a row with only an
``nzb_path2`` has a list of one (made here when it is read), so no row needs a manual step.

What a proof does not show: the import, the first bytes' probe, same_cut and three small reads say
the release opens, is the same cut with the same tracks and delivers bytes at the start, middle and
end. They do not show that the audio, the encode or the bytes a rebuild writes are right; only a
rebuild shows that. A failed proof moves an entry down (a durable one out); it never touches a file
and a rebuild may still try it.

An entry that failed its proof holds none of the MAX_BACKUPS places. It stays behind them, so no search takes that
upload again, a rebuild has it as a last resort and a file with nothing better keeps its way back. Refused on facts of
the two files (``refused``) it is not proven again while the row has this file; any other failure is asked again after
PROVE_RETRY_S, for a provider or an import can recover.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time

from . import state as st

log = logging.getLogger(__name__)

KEY = "backups:"
BY_TWINS = "by_twins:"  # per row: the sha256 of the file that was offloaded only because two identical uploads stand behind its own (classgate "twins")
NEXT = "backups_next:"  # per row: no top-up search before this time
LATE = "backups_late"  # see Late
LATE_S = 3 * 86400.0
GONE = "backups_gone:"  # per row: [since when, the uploads its searches found gone]: not asked for again for FILL_RETRY_S
TRIED = "backups_tried:"  # per row: when its proof last could not be answered
WHY = "backups_why:"  # per row: {reason: how many} of the releases its last top-up search dropped, no titles
# what a proof says that stays true as long as neither file changes (substitute.same_cut, qualify.score_restore)
FACTS = re.compile(r"a noticeably smaller picture|another (cut|resolution|format class)|it has (fewer subtitle|no \w+ track)|it lacks the "
                   r"|its first sound track |its \w+ in .* is worse than ours|its Dolby Vision has no HDR10|no sound track was found")
WAITING = "backups_waiting"  # the episodes that were due and did not get their turn in the last night's top-up
MAX_BACKUPS = 3
DEAD_MAX = 50  # a search reads each one's NZB to know it again; one past this could be fetched and proven a second time
# A night's top-up takes at most FILL_SHARE of a day's grabs and searches (the indexers' configured
# budgets, summed), so the rest is left for offloads, a viewer's live search and swaps. A file
# takes about 2 grabs (candidates are verified by grab) and 4 searches (a search reads up to 3 pages).
FILL_SHARE = 0.4
NIGHT_GRABS = 500  # NZB downloads of the top-ups in any 24 h, all sites together (the owner's number)
ROW_GRABS, ROW_S = 25, 600.0  # one file's share of a night: a search goes through its releases until three are whole, however many are gone
GRABS_PER_FILE = 2
SEARCHES_PER_FILE = 4
DEFAULT_DAY = (10, 30)  # the indexer client's default grab and search budgets per indexer
FILL_RETRY_S = 30 * 86400.0  # a row searched is not searched again for this long, found or not (`merge`: a copy died, at once)
GRABBED = "backup_fill_grabs"  # kv: [when the 24 h began, the top-ups' downloads since]
UNSURE_MAX = 5  # searches in a row with an answer missing end the night's top-up
PROVE_FILES = 15  # proofs per night, so about 500 rows get one in a month: each one import and about 10 MiB read, no indexer call
PROVE_RETRY_S = 7 * 86400.0
PROVE_REMOTE = (500, 3 * 3600.0)  # ... with TIERING_FULLY_REMOTE: what fits in 3 hours (one is 20 MB and, with the providers busy or not, 15 s to 3 min)
SPOT_LEN = 1 << 20


def grabbed(db, now, n=0, s=st) -> int:
    """The top-ups' NZB downloads in the 24 h that run, with `n` more: the nightly's and a swap's own add up, side by side."""
    def add(cur):
        since, had = cur or (0, 0)
        return [now, n] if now - since >= 86400 else [since, had + n]
    return s.kv_update(db, GRABBED, add)[1]


def day_budget(indexers) -> tuple[int, int]:
    """(grabs, searches) the configured indexers allow in a day, all of them together."""
    try:
        ix = list(indexers.indexers)
        return (sum(indexers._budget("grab", i.name) for i in ix),
                sum(indexers._budget("search", i.name) for i in ix))
    except AttributeError:  # not a Newznab client: the defaults for one indexer
        return DEFAULT_DAY


def fill_caps(day) -> tuple[int, int, int]:
    """(files, grabs, searches) one night's top-up may use, from a day's (grabs, searches). The grabs are counted as they
    are made: an NZB stored before (a season pack, taken for another episode) costs none."""
    grabs, searches = min(NIGHT_GRABS, int(day[0] * FILL_SHARE)), int(day[1] * FILL_SHARE)
    if os.environ.get("TIERING_FULLY_REMOTE", "").strip() == "1":
        grabs -= grabs // 5  # left for the copies of releases about to be swapped in (shortstart.gather)
    return max(1, searches // SEARCHES_PER_FILE), grabs, searches


def _of(rec, row) -> dict:
    """The record when it was made for the row's file. An arr upgrade keeps the row's id, and proofs against
    the old file would outrank every backup of the new one: then only the old archives' names are left
    ("old"), so the orphan cleanup still finds them."""
    if not isinstance(rec, dict):
        return {}
    if None in (rec.get("size"), row.get("size")) or rec["size"] == row["size"]:
        return rec
    return {"old": _named(rec)}


def _named(rec) -> list[str]:
    return [e["nzb"] for e in rec.get("list") or [] if isinstance(e, dict) and e.get("nzb")] \
        + [p for p in [*(rec.get("dead") or []), *(rec.get("old") or [])] if isinstance(p, str)]


def _rec(db, row, s=st) -> dict:
    return _of(s.kv_get(db, KEY + str(row["id"])), row)


def forget(db, id, s=st) -> None:
    """Drop a row's record and its marks: the row has no file any more (the orphan cleanup)."""
    for k in (KEY, NEXT, TRIED, BY_TWINS, GONE, WHY):
        s.kv_del(db, k + str(id))


def media_bytes(raw) -> int | None:
    """The bytes of the NZB's files that are not PAR2 (about the upload's size): what the listing gives
    without a download."""
    from xml.etree.ElementTree import ParseError, iterparse
    import io
    n, cur, par2 = 0, 0, False
    try:
        for ev, el in iterparse(io.BytesIO(raw), events=("start", "end")):
            tag = el.tag.rsplit("}", 1)[-1]
            if ev == "start" and tag == "file":
                cur, par2 = 0, ".par2" in (el.get("subject") or "").lower()
            elif ev == "end" and tag == "segment":
                cur += int(el.get("bytes") or 0)
            elif ev == "end" and tag == "file":
                n += 0 if par2 else cur
                el.clear()
    except (ParseError, ValueError):
        return None
    return n or None


def new_entry(path, raw=None, diff=None, seen=None) -> dict:
    from .qualify import content_key
    diff = dict(diff or {})
    if raw and "bytes" not in diff and (n := media_bytes(raw)):
        diff["bytes"] = n
    return {"nzb": path, "hash": content_key(raw) if raw else None, "seen": seen,
            "proven": None, "diff": diff}


def _entries(rec, row) -> list[dict]:
    """The record's entries, best first as stored; the row's nzb_path2 leads when the list does not hold it."""
    es = [e for e in (rec.get("list") or []) if isinstance(e, dict) and e.get("nzb")]
    p2 = row.get("nzb_path2")
    if p2 and all(e["nzb"] != p2 for e in es):
        es.insert(0, new_entry(p2))
    return es


def load(db, row, s=st) -> list[dict]:
    """The row's backups, best first, those that failed their proof last. The row's nzb_path2 leads when the list does not hold it."""
    return _cut(_entries(_rec(db, row, s), row))


def _cut(es) -> list[dict]:
    return [e for i, e in enumerate(es) if i < MAX_BACKUPS or _tier(e) == 2]


def refused(e) -> str:
    """Why the release can never stand in for this file, by facts of the two files, or ""."""
    p = e.get("proven") or {"ok": True}
    return "" if p.get("ok") or not FACTS.match(why := str(p.get("why"))) else why


def paths(db, row, s=st) -> list[str]:
    return [e["nzb"] for e in load(db, row, s)]


def dead(db, row, s=st) -> list[str]:
    return [p for p in (_rec(db, row, s).get("dead") or []) if isinstance(p, str)]


def all_paths(db, row, s=st) -> list[str]:
    """Every archive the row's record names, on its list, dead or of the file before (what the orphan cleanup may remove)."""
    return _named(_rec(db, row, s)) + ([row["nzb_path2"]] if row.get("nzb_path2") else [])


def film_size(row, es, path) -> int | None:
    """The size of the film in the upload `path`: ours for its twins and, when every byte of it was read and hashed at the
    offload (the row's sha256), for our own; for one of the backups `es` what its proof's import showed. None: not
    on record."""
    if path == row.get("nzb_path"):
        return row.get("size") if row.get("sha256") else None
    if path in [n for _, n in st.twins(row)]:
        return row.get("size")
    facts = next(((e.get("proven") or {}).get("facts") or {} for e in es if e["nzb"] == path), {})
    return (facts.get("size") or [None])[-1]


def _tier(e) -> int:
    p = e.get("proven")
    return 1 if not p else (0 if p.get("ok") else 2)  # proven, unproven, failed its proof


def _own(row) -> dict:
    """What the row's own file is, from what is known without a read: its name, size and resolution."""
    from .newznab import edition_of, language_tags
    from .qualify import name_tags, release_name_of, source_resolution
    return {"name": release_name_of(row), "title": row.get("title"), "size": row.get("size"),
            "res": source_resolution(row), "cut": name_tags(row, edition_of), "lang": name_tags(row, language_tags)}


_SOURCES = frozenset({"remux", "bluray", "web dl", "webrip"})


def _kinds(title) -> tuple:
    """(HDR kinds, video codec) a release name says."""
    from .qualify import _AV1, _HDR, _HEVC
    hdr = frozenset("dv" if x in ("dv", "dovi") or "vision" in x else "hdr"
                    for x in (m.lower() for m in _HDR.findall(title)))
    return hdr, "av1" if _AV1.search(title) else "hevc" if _HEVC.search(title) else "avc"


def closeness(e, own) -> tuple:
    """How far the entry is from the original, by what is known without a download (smaller is closer;
    an unknown part counts as the same): the cut, a remux when ours is none, the resolution (the nearest first), the HDR kinds, the
    source (Blu-ray, remux, web), the video codec, the size (tenths of the original's; the proof's read
    of the file when there is one, else the NZB's), the first sound track (the proof's codec and
    channels) and the name's language and sound words."""
    from .newznab import edition_of, language_tags, parse_resolution
    from .qualify import REMUX, _AUDIO_TAGS, _clean, _nearest_first
    d, p = e.get("diff") or {}, (e.get("proven") or {}).get("facts") or {}
    title = d.get("title") or ""

    def pair(k):  # the proof's [ours, theirs]
        v = p.get(k)
        return v if isinstance(v, list) and len(v) == 2 else (None, None)
    cut = lang = src = shared = hdr_d = codec_d = 0
    if title:
        cut = int(edition_of(title, own["title"]) != own["cut"])
        lang = len(language_tags(title, own["title"]) ^ own["lang"])
        hdr, codec = _kinds(title)
        ohdr, ocodec = _kinds(own["name"])
        t, ot = ({x.replace("webdl", "web dl") for x in _AUDIO_TAGS.findall(_clean(n))} for n in (title, own["name"]))
        src, shared, hdr_d, codec_d = len((t ^ ot) & _SOURCES), len(t & ot), len(hdr ^ ohdr), int(codec != ocodec)
    mh, nh = pair("hdr")
    if mh is not None and nh is not None:  # the proof read both pictures
        hdr_d = len(set(mh) ^ set(nh))
    mc, nc = pair("vcodec")
    if mc and nc:
        codec_d = int(mc != nc)
    res = d.get("resolution") or (parse_resolution(title) if title else 0)
    ms, ns = pair("size")
    ms, ns = ms or own["size"], ns or d.get("bytes")
    size_d = round(abs(ns / ms - 1) * 10) if ms and ns else 0
    mt, nt = pair("tracks")
    sound = sum(a != b for a, b in zip(mt[0], nt[0])) if mt and nt else 0
    return (cut, bool(REMUX.search(title)) and not REMUX.search(own["name"]), _nearest_first(own["res"])(res) if res else (0, 0), hdr_d, src, codec_d, size_d, sound, lang, -shared)


def _ranked(entries, own) -> list[dict]:
    return _cut(sorted(entries, key=lambda e: (_tier(e), closeness(e, own))))


def _write(db, row, fn, s=st):
    """The row's record after ``fn(entries, dead)`` -> (entries, dead), in one atomic read-modify-write (the nightly
    check, a top-up and a proof run on other threads). Entries come out ranked and cut to MAX_BACKUPS. Returns
    the first entry's path (what nzb_path2 must be), or None."""
    key = KEY + str(row["id"])
    own = _own(row)  # may probe the file: not inside the write transaction

    def go(cur):
        rec = _of(cur, row)
        es, dd = fn(_entries(rec, row), [p for p in rec.get("dead") or [] if isinstance(p, str)])
        out = {"list": _ranked(es, own), "dead": dd[-DEAD_MAX:], "size": row.get("size") or rec.get("size")}
        return {**out, "old": rec["old"]} if rec.get("old") else out
    upd = getattr(s, "kv_update", None)
    if upd is None:  # an in-memory test state
        out = go(s.kv_get(db, key))
        s.kv_set(db, key, out)
    else:
        out = upd(db, key, go, None)
    return out["list"][0]["nzb"] if out["list"] else None


def save(db, row, entries, dead_add=(), s=st) -> str | None:
    """Store the list (proven first, then the closest, MAX_BACKUPS at most, and those that failed) and return its first
    path: what nzb_path2 must be."""
    return _write(db, row, lambda _es, dd: (list(entries), [p for p in dd if p not in dead_add] + list(dead_add)), s)


def sync(db, row, first, s=st) -> None:
    """nzb_path2 follows the first entry (the row's state as it is now)."""
    cur = s.get(db, row["id"])
    if cur is not None and cur.get("nzb_path2") != first:
        s.update_if(db, row["id"], cur["state"], nzb_path2=first)


def best_proven(db, row, s=st) -> dict | None:
    for e in load(db, row, s):
        if (e.get("proven") or {}).get("ok"):
            return e
    return None


def set_proof(db, row, path, res, s=st, now=None) -> None:
    """Store a proof's result on the entry. Failed: it moves down, and out when the refusal is
    durable (the caller says so). Nothing else changes."""
    now = time.time() if now is None else now
    out = not res.get("ok") and res.get("durable")

    def fn(es, dd):
        for e in es:
            if e["nzb"] == path:
                e["proven"] = {**res, "ts": now}
        # not twice: choose's own refusal put it there before the nightly proof stores the same result
        return ([e for e in es if e["nzb"] != path] if out else es), dd + ([path] if out and path not in dd else [])
    sync(db, row, _write(db, row, fn, s), s)
    s.log_event(db, row["id"], "backup_proof", {"ok": bool(res.get("ok")), "why": res.get("why"),
                                               "spots": res.get("spots")})


def merge(db, row, seen, gone=(), s=st, was_dead=()) -> str | None:
    """The nightly check's result on the current list: the entries of ``seen`` (as the check saw them) take
    their ``seen`` and ``hash`` (a new one is added), those of ``gone`` leave for the dead list; proofs
    stay as a thread that proved meanwhile left them. ``was_dead``: the dead list the check began with; an entry that
    died since is not put back, one that was dead then and is found again may be. Returns the first path."""
    seen = {e["nzb"]: e for e in seen}

    def fn(es, dd):
        out = [e for e in es if e["nzb"] not in gone]
        for e in out:
            k = seen.pop(e["nzb"], None)
            if k is not None:
                e["seen"], e["hash"] = k.get("seen"), k.get("hash") or e.get("hash")
        dd = [p for p in dd if p not in gone] + list(gone)
        # an entry a proof failed for meanwhile (dead now) is not put back by the check that loaded it earlier
        return out + [v for k, v in seen.items() if k not in dd or k in was_dead], dd
    if gone:
        s.kv_del(db, NEXT + str(row["id"]))  # its replacement is searched tonight, not a month after the last search
    return _write(db, row, fn, s)


def add(db, row, new, s=st) -> str | None:
    """New entries join the row's list (those whose upload it holds already are skipped); returns the first path."""
    def fn(es, dd):
        have, add = {e.get("hash") for e in es}, []
        for e in new:
            if not e.get("hash") or e["hash"] not in have:
                add.append(e)
                have.add(e.get("hash"))
        return es + add, dd
    return _write(db, row, fn, s)


def _ids(paths_) -> frozenset:
    from .newznab import nzb_segment_ids, read_archived
    out = frozenset()
    for p in paths_:
        try:
            out |= nzb_segment_ids(read_archived(p))
        except Exception:  # noqa: BLE001  # an archive that cannot be read excludes nothing
            pass
    return out


def par2_ruled_out(db, row, read_nzb, now=None, s=st) -> bool:
    """True only when a PAR2 repair cannot help this row's own upload: it has no recovery volumes,
    or its last tries ended for good. Lost slices are not counted (that needs the PAR2 index and
    the stub, not a night's pass), so a row with recovery data is not ruled out."""
    from . import repair
    from .qualify import content_key
    try:
        raw = read_nzb(row["nzb_path"])
        if not sum(n for n, _ in repair.plan_vols(raw)):
            return True
        return not repair.allowed(s.kv_get(db, repair.KEY + str(row["id"])), content_key(raw),
                                  time.time() if now is None else now)
    except Exception:  # noqa: BLE001  # not readable: not ruled out
        return False


def prove_some(db, rows, prove, stop=None, s=st, now=None, remote=False, clock=time.monotonic) -> int:
    """Prove up to PROVE_FILES backups of these rows: the first entry that is unproven (or failed
    long ago and not for good: `refused`), rows with no proven backup first, and among those a backup never tried before one
    tried again (else the retries of the first few rows take every night and no later row is
    proven). `prove(row, path)` -> {"ok", "why", "durable", "facts", "spots"}
    (substitute.prove_backup). A proof that could not be answered leaves no verdict, only the time of
    the try (kv TRIED): for PROVE_RETRY_S the row goes after every other one, so a row that can never
    be answered is tried when a slot is free and does not hold the front. Returns how many were proven.
    `remote` (TIERING_FULLY_REMOTE): up to PROVE_REMOTE, both backups a file needs, files that can come to three
    copies first and movies before TV; a proof without the checksums counts as none."""
    now = time.time() if now is None else now
    files, seconds = PROVE_REMOTE if remote else (PROVE_FILES, None)
    t0, todo = clock(), []
    for r in rows:
        row = s.get(db, r["id"])
        if row is None or row["state"] != "offloaded":
            continue
        es = load(db, row, s)
        pend = [e for e in es if not e.get("proven")
                or (not refused(e) and (not e["proven"].get("ok") or remote and not e["proven"].get("crc")) and now - float(e["proven"].get("ts") or 0) >= PROVE_RETRY_S)]
        if pend:
            new = [e for e in pend if not e.get("proven")]
            tried = float(s.kv_get(db, TRIED + str(row["id"])) or 0)
            first = (bool(row.get("twin_nzb_path")) + sum(_tier(e) < 2 for e in es) < 2, row.get("kind") != "movie") \
                if remote else (any((e.get("proven") or {}).get("ok") for e in es),)
            todo += [(tried > 0 and now - tried < PROVE_RETRY_S, first, not new, tried, str(row["id"]), row, e["nzb"])
                     for e in (new or pend)[:2 if remote else 1]]
    todo.sort(key=lambda t: t[:5])
    n = 0
    for *_, tried, _, row, path in todo[:files]:
        if stop is not None and stop() or seconds is not None and clock() - t0 >= seconds:
            break
        try:
            res = prove(row, path)
        except Exception as e:  # noqa: BLE001  # a fault is no verdict: tried again, after the rows not tried yet
            log.warning("backup proof %s: %s", str(row["id"])[:8], type(e).__name__)
            s.kv_set(db, TRIED + str(row["id"]), now)
            continue
        if tried:
            s.kv_del(db, TRIED + str(row["id"]))
        set_proof(db, row, path, res, s, now)
        n += 1
    return n


def by_twins(db, row, s=st) -> bool:
    """Did this very file go by its two identical uploads (BY_TWINS)? An arr upgrade keeps the row's id, not its sha256."""
    return bool(row.get("sha256")) and s.kv_get(db, BY_TWINS + str(row["id"])) == row["sha256"]


def wants_twin(db, row, s=st) -> bool:
    """Is an identical upload still to be found for the row: one, or two when it went by them?"""
    return len(st.twins_raw(row)) < (2 if by_twins(db, row, s) else 1)  # a twin on the own path is imported again, not searched for


def clear_stale_twins(db, s=st) -> int:
    """At a start: a version that knows no second twin may have run meanwhile. It is cleared on a row whose file was replaced;
    where only the first was dropped it moves up, and where it was found again as the first it counts once."""
    n = 0
    for id, in db.execute("SELECT id FROM files WHERE twin2_nzb_path IS NOT NULL OR twin2_remote_path IS NOT NULL").fetchall():
        row = s.get(db, id)
        keep = st.twins_raw(row if by_twins(db, row, s) else {**row, "twin2_nzb_path": None, "twin2_remote_path": None})
        new = st.twin_fields([(r, p) for i, (r, p) in enumerate(keep) if p not in [x for _, x in keep[:i]]])
        if any(row[k] != v for k, v in new.items()):
            n += s.update_if(db, id, row["state"], **new)
    return n


def grabs_left(db, used=0, s=st, now=None) -> int:
    """NZB downloads left of NIGHT_GRABS in these 24 h, which the top-ups and the offloads' search for twins share, after
    `used` more are counted."""
    return NIGHT_GRABS - grabbed(db, time.time() if now is None else now, used, s)


class Late:
    """The top-up's imports that AltMount had not finished, by their NZB: [job id, the film, begun, last waited for]. Such a
    film comes first the next night and goes on with its import; one that nobody goes on with is removed (`clear`)."""
    def __init__(self, db, now, s=st):
        self.db, self.now, self.s, self.rid = db, now, s, None

    def all(self) -> dict:
        return self.s.kv_get(self.db, LATE) or {}

    def _put(self, key, v):
        self.s.kv_update(self.db, LATE, lambda d: {k: x for k, x in {**(d or {}), key: v}.items() if x})

    def job(self, raw):
        return (self.all().get(hashlib.sha256(raw).hexdigest()) or [None])[0]

    def begin(self, raw, job):
        key = hashlib.sha256(raw).hexdigest()
        self._put(key, [job, self.rid, (self.all().get(key) or [0, 0, self.now])[2], self.now])

    def end(self, raw):
        self._put(hashlib.sha256(raw).hexdigest(), None)

    def slow(self, rid) -> bool:
        """Did an import take too long this night? Then no other one is begun, or each film would leave one more behind."""
        return any(self.now - asked < 43200 and (r != rid or asked == self.now) for _, r, _, asked in self.all().values())

    def clear(self, importer, uses_path, came):
        """Removes an import whose film had its whole turn (`came`) without going on with it, or that is LATE_S old. Only
        once AltMount has finished it: asked before that it says it removed it, and the import goes on."""
        from .altmount import ImportFailed, ImportTimeout
        for key, (job, rid, begun, _) in self.all().items():
            old = self.now - begun >= LATE_S
            if uses_path is None or not old and rid not in came:
                continue
            try:
                if not uses_path(importer.within(0).finish(job)):
                    importer.remove(job)
            except ImportFailed:
                pass  # finish removed it
            except ImportTimeout:
                if not old:
                    continue  # else AltMount does not know it any more
            except Exception as e:  # noqa: BLE001
                log.warning("backup top-up: an import could not be removed (%s)", type(e).__name__)
                continue
            self._put(key, None)


def fill(db, rows, *, search, archive, stop=None, counted=None, searches=None, now=None, day=DEFAULT_DAY, s=st,
         clock=time.monotonic) -> int:
    """Top short lists up, a few rows a night: movies before TV, files with fewer than three copies first, of them those never
    searched, then the one searched longest ago, then the fewest backups, so a row that cannot be filled does not keep its turn ahead of the others.
    `archive(row, raw, title)` -> path; `search(row, exclude_ids, need, over)` ->
    qualify.score_with_packs' result with its "candidates" (`over()` is true once the night's grab allowance is used: the verify it builds must then answer None).
    Its "twin" is a second upload of the very same file: it becomes the row's twin, read before every backup;
    "twin_unsure": there may be another, so the next night asks again when the row still wants one.
    `counted(count)`: the indexers' client, whose downloads inside go through `count` (NewznabClient.counted): each is booked
    as it is requested, and refused when the night's or the file's share is used, or when it is to stop. A file cut short
    (ROW_GRABS, ROW_S) keeps what was found and comes again after the others.
    `searches()` -> how many the indexers' client has made. Rows with no backup at all are
    left to the nightly's own search. `day`: (grabs, searches) the indexers allow in a day (day_budget).
    Returns how many rows were searched."""
    from contextlib import nullcontext

    from .newznab import GrabBudgetSpent, NewznabError
    from .qualify import NZB_WAITS, content_key, source_resolution
    max_files, max_grabs, max_searches = fill_caps(day)
    now = time.time() if now is None else now
    counted, searches = counted or (lambda _count: nullcontext()), searches or (lambda: 0)
    todo, late = [], {v[1] for v in Late(db, now, s).all().values()}
    for r in rows:
        row = s.get(db, r["id"])
        if row is None or row["state"] != "offloaded" or not (row.get("nzb_path") or row.get("nzb_path2")):
            continue
        es = load(db, row, s)
        n = sum(_tier(e) < 2 for e in es)
        nxt = float(s.kv_get(db, NEXT + str(row["id"])) or 0)  # when it is due again; 0: never searched
        if any(refused(e) and float(e["proven"].get("ts") or 0) > nxt - FILL_RETRY_S for e in es):
            nxt = min(nxt, now)  # refused since that search, which stopped at as many as it needed: the next ones are not a month away
        want, by = row.get("nzb_path") and wants_twin(db, row, s), by_twins(db, row, s)
        first = want and str(row["id"]) in late  # its import goes on
        if (es or by) and (nxt <= now or first) and (n < MAX_BACKUPS or want):
            todo.append((not first, row.get("kind") != "movie", n + len(st.twin_pairs(row)) >= 2 and not (want and by), nxt > 0, nxt,
                         os.path.dirname(row.get("lib_path") or ""), n, str(row["id"]), row))  # a season together: one pack can serve it
    todo.sort(key=lambda t: t[:8])
    s0, t0, mine = searches(), 0.0, 0
    done = unsure = 0

    def over():
        return stop is not None and stop() or clock() - t0 >= ROW_S or grabbed(db, now, 0, s) >= max_grabs

    def count(sent):
        nonlocal mine
        if sent:
            mine += 1
            grabbed(db, now, 1, s)
        elif mine >= ROW_GRABS or over():
            raise GrabBudgetSpent("the top-up's share is used")
    for *_, rid, row in todo:
        t0, mine = clock(), 0
        if done >= max_files or over() or done and searches() - s0 >= max_searches:
            break
        s.kv_set(db, NEXT + rid, now + FILL_RETRY_S)  # before the search, as substitute does
        done += 1
        es = load(db, row, s)
        need = MAX_BACKUPS - sum(_tier(e) < 2 for e in es)
        try:
            exclude = _ids([row["nzb_path"], *(t[1] for t in st.twins(row)), *(e["nzb"] for e in es), *dead(db, row, s)])
            with counted(count):
                sc = search(row, exclude, need, over)
        except NewznabError:  # every indexer failed or its budget is spent: tomorrow, not in 3 days
            s.kv_set(db, NEXT + rid, now)  # not deleted: it was tried, so it goes behind the rows never searched
            break
        except Exception as e:  # noqa: BLE001
            log.warning("backup top-up %s: %s after %d NZBs, %.0f s", rid[:8], type(e).__name__, mine, clock() - t0)
            continue
        if "why" in sc:
            s.kv_set(db, WHY + rid, sc["why"])
        fresh = [new_entry(archive(row, c["nzb"], c["title"]), c["nzb"],
                           {"title": c["title"], "resolution": c["resolution"],
                            "source_resolution": source_resolution(row)}, seen=now)
                 for c in (sc.get("candidates") or [])[:need]
                 if not any(e.get("hash") == content_key(c["nzb"]) for e in es)]
        if fresh:
            sync(db, row, add(db, row, fresh, s), s)
            s.log_event(db, rid, "backup_added", {"count": len(fresh), "list": len(es) + len(fresh)})
        if (t := sc.get("twin")) and s.update_if(db, rid, "offloaded", **st.twin_fields(
                [*st.twins_raw(row)[:1], (t["remote_path"], archive(row, t["nzb"], t["title"]))])):
            s.log_event(db, rid, "twin_found", {})
        # one site's budget is spent and the other still finds, or one NZB has to wait a day: the next file is not held up
        cut = sc.get("unsure") and (mine >= ROW_GRABS or clock() - t0 >= ROW_S)
        unsure = unsure + 1 if sc.get("unsure") and not (fresh or cut) and NZB_WAITS not in (sc.get("why") or ()) else 0
        log.info("backup top-up %s: %d NZBs, %d backups%s found, %.0f s%s", rid[:8], mine, len(fresh),
                 " and a twin" if sc.get("twin") else "", clock() - t0, ", cut short" if cut else "")
        if sc.get("unsure") or sc.get("twin_unsure") and wants_twin(db, s.get(db, rid), s):
            s.kv_set(db, NEXT + rid, now)  # as above: one row that is unsure every time must not stop the rest for ever
        if unsure >= UNSURE_MAX:  # a provider or indexer does not answer: more rows would not fare better
            break
    s.kv_set(db, WAITING, sum(r.get("kind") != "movie" for *_, r in todo[done:]))
    return done
