"""Who gets by with less on local disk. A short start (TIERING_SHORT_START_S of play instead of TIERING_HEAD_MIN_S): a
movie nobody watched for QUIET_S, with another release that could fill a lost stretch. Almost nothing
(TIERING_FULLY_REMOTE, ops.small_head): a file with COPIES whole uploads on record. Anything that cannot be told is a no."""
from __future__ import annotations

from . import backups, plex_watch, state as st

QUIET_S = 182 * 86400
COPIES = 3  # the file's own upload and two others


def unquiet(db, rk, now) -> str:
    """Why the movie Plex calls `rk` may be watched again soon, or "": played by any account, or added, in the last
    182 days. Our own record of plays counts too (a wiped Plex history); a Plex that does not answer counts as watched."""
    if not rk:
        return "Plex does not know the movie"
    if now - st.last_plays(db).get(str(rk), 0.0) < QUIET_S:
        return "watched in the last 182 days"
    try:
        seen = plex_watch.last_seen(rk)
    except Exception as e:  # noqa: BLE001
        return f"Plex did not say when it was last watched ({type(e).__name__})"
    return "watched or added in the last 182 days" if now - seen < QUIET_S else ""


def found(detail) -> bool:
    """Every article is on some provider (qualify.stat_detail). A capped list of what one lacks cannot tell."""
    got = list(detail.values())
    if any(v.get("status") == "ok" for v in got):
        return True
    if not got or any(v.get("status") != "missing" or v.get("missing_ids") is None
                      or v.get("missing", 0) > len(v["missing_ids"]) for v in got):
        return False
    return not set.intersection(*(set(v["missing_ids"]) for v in got))


def _listed(db, row) -> list[dict]:
    """The row's backups, or none when it went by its identical uploads: a rebuild from another release misses that class's picture mark."""
    return [] if backups.by_twins(db, row) else backups.load(db, row)


def spares(db, row) -> list[str]:
    """The NZBs that could fill a lost stretch of the row: its twin, and the backups that did not fail their proof."""
    return [n for _, n in st.twins(row) if n] + [e["nzb"] for e in _listed(db, row) if backups._tier(e) < 2]


def first_ids(raw, size, end) -> list[str]:
    """The articles of an NZB that hold the first `end` of the file's `size` bytes, and a few more; [] when they cannot be
    told (a season pack). Articles are taken for equally big, which they are but for a file's last."""
    from .usenet_read import PAR2, nzb_entries, volume_no
    if (backups.media_bytes(raw) or 0) > 1.3 * size:
        return []
    files = [(volume_no(s), ids) for s, ids in nzb_entries(raw) if not PAR2.search(s)]  # the biggest first
    if any(n for n, _ in files):
        files = sorted((f for f in files if f[0]), key=lambda f: f[0])
    ids = [i for _, part in files for i in part]
    return ids[:-(-len(ids) * end // size) + 5]


def others(db, row) -> list[str]:
    """The uploads beside the row's own that were opened and found right: its byte-identical twin first, then the backups
    whose proof read articles by their checksum (substitute.prove_backup)."""
    return [n for _, n in st.twin_pairs(row) if n] + [
        e["nzb"] for e in _listed(db, row) if (p := e.get("proven") or {}).get("ok") and p.get("crc")]


def gather(db, row, d) -> str:
    """The other copies of a release that is about to come in with only its smallest part on disk (`row`: as it will be, its
    start written): searched, stored and opened now, where the top-up would do it some later night. Why it does not have
    COPIES whole uploads, or ""."""
    from contextlib import nullcontext

    from .newznab import GrabBudgetSpent
    from .qualify import Fit, source_resolution
    from .substitute import LOCAL_OPEN, prove_backup
    ix, now = d.indexers, d.clock()
    most = min(backups.NIGHT_GRABS, int(backups.day_budget(ix)[0] * backups.FILL_SHARE))

    def left():
        return backups.grabbed(db, now) < most

    def count(sent):  # each booked as it is requested, as the top-up that may run beside it does
        if sent:
            backups.grabbed(db, now, 1)
        elif not left():
            raise GrabBudgetSpent("the day's NZB downloads are used up")

    came = False

    def busy():
        """Somebody pressed play on the old file, whose lock the swap holds. Once seen it stays so."""
        nonlocal came
        came = came or d.plex_idle is not None and not d.plex_idle()
        return came

    def whole(raw):
        return None if busy() else {"ok": True, "missing": False}.get(d.stat_both(raw))
    if not left():
        raise OSError("the day's NZB downloads are used up")
    with getattr(ix, "background", nullcontext)(), ix.counted(count):
        sc = d.score(row, ix, d.ids_of(d.read_nzb(row["nzb_path"])), stop_at=COPIES, fit=Fit(),
                     verify=lambda raw: whole(raw) if left() else None)
    backups.add(db, row, [backups.new_entry(d.archive(c["nzb"], c["title"]), c["nzb"], {
        "title": c["title"], "resolution": c["resolution"], "source_resolution": source_resolution(row)}, seen=now)
        for c in sc.get("candidates") or []])
    for e in backups.load(db, row):
        if len(others(db, row)) < COPIES - 1:
            if busy():
                return LOCAL_OPEN
            backups.set_proof(db, row, e["nzb"], prove_backup(db, row, d, e["nzb"]), now=now)
    why = copies(db, row, d.read_nzb, lambda p: whole(d.read_nzb(p)))
    if busy():
        return LOCAL_OPEN
    if why and sc.get("unsure"):
        raise OSError("a search site or a provider did not answer")
    return why


def no_spare(db, row) -> bool:
    """True when every release known for the row was looked at and none loses nothing against it (`others`: a proof asks for the
    same cut, resolution, HDR, sound and subtitles, and for a picture that is not noticeably smaller)."""
    return not others(db, row) and bool(st.kv_get(db, backups.NEXT + str(row["id"]))) \
        and all(e.get("proven") for e in backups.load(db, row))


def copies(db, row, read_nzb, whole, pool=None) -> str:
    """Why the row does not have COPIES whole uploads, or "". Each names every part of its files, has every article on every
    provider (`whole(path)`, asked now) and shares no article with the others; the others were opened before (`others`).
    Only film data counts. With `pool(ids)` -> how many of these articles no provider has (None: not told), the row's own
    upload, which plays today, needs each article on one provider only: a play reads from all of them as one pool.
    It does not show that every article's body is good: a bad one shows when it arrives."""
    from .newznab import nzb_segment_ids
    from .usenet_read import film_ids, nzb_gap
    have: list = []
    es = backups.load(db, row)
    for p in [row.get("nzb_path"), *others(db, row)]:
        try:
            raw = read_nzb(p) if p else b""
            ids = nzb_segment_ids(raw) if p else frozenset()
        except Exception as e:  # noqa: BLE001  # an archive that cannot be read is no copy
            raw, ids = b"", frozenset()
            why = f"its NZB cannot be read ({type(e).__name__})"
        else:
            why = nzb_gap(raw, size := backups.film_size(row, es, p)) if p else "no NZB"
        if not why and not ids:
            why = "its NZB names no article"
        if not why and any(ids & x for x in have):
            continue  # the same upload again
        if not why and not have and pool:
            if gone := pool(film := film_ids(raw, size)):
                why = gone if isinstance(gone, str) else f"{gone} of its {len(film)} film-data articles are on no provider"
            elif gone is None:
                why = "a provider did not answer"
        elif not why and not whole(p):
            why = "not every article was found on every provider"
        if why:
            if not have:
                return f"its own upload: {why}"
            continue
        have.append(ids)
        if len(have) == COPIES:
            return ""
    return f"{len(have)} of {COPIES} copies are whole"
