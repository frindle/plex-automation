"""Independent confirmation that a lost row's exact copy is really gone.

One failed promote is never proof. ``confirm`` is what the re-download flow asks before it
acts on a row, and it answers from evidence the promote did not use:

1. AltMount still has the import (a 404 on the remote path is a lost import, not a lost
   file): it is imported again from the stored NZB and the row's remote path follows.
2. Every article of the exact NZB is asked for (STAT) on every provider. A provider that
   cannot be asked is "unsure", never "gone". Articles are judged one by one, not provider by
   provider: AltMount reads each article from whichever provider has it, so one provider missing
   article A and the other missing article B is a whole copy. Only articles missing on every
   provider count, and those are asked for again before they are believed. A provider lists at most
   100 missing ids per check: when one lacks more than its list holds, the articles are asked again in
   parts of 100 (only those another provider's full list names, or every article when no list is full).
3. With every article present somewhere, the chunk that failed is read again, after the pauses the
   caller's recheck waits out.

An NZB on disk that does not parse (or has no segment) says nothing about the providers: no article
was asked, so it is never "gone". ``nzb_corrupt`` is logged (the runner alerts it once) and the chunk
read alone decides between "readable" and "unsure".

``"readable"``: the copy is fine (or was just imported again): nothing is lost.
``"gone"``: articles are missing on every provider, or the chunk still reads wrong.
``"unsure"``: nothing can be said; the caller waits.
"""
from __future__ import annotations

import json
import logging
import os

from .state import twin_pairs

log = logging.getLogger("tiering.lostcheck")


def failed_offset(state, db, row):
    """The offset of the chunk the last failed promote stopped on (its ``failed`` event) or the
    nightly read-back found wrong (``readback_wrong``), or the first byte of the middle when there
    is none (a read error names no chunk)."""
    try:
        for ev in reversed(state.events(db, row["id"])):
            if ev.get("kind") in ("failed", "readback_wrong") and isinstance(ev.get("detail"), dict) \
                    and ev["detail"].get("offset") is not None:
                return int(ev["detail"]["offset"])
    except Exception:  # noqa: BLE001
        pass
    return int(row.get("head_len") or 0)


def _manifest_follows(manifest_dir, id, remote, reader=None):
    """Point the row's manifest at `remote`: tierfs reads the manifest's remote path, the promote the
    row's. With `reader` (the row's own path answered, nothing was imported now) only a manifest whose
    own path answers 404 is moved; one that still answers, or cannot be asked, is left alone."""
    if not manifest_dir:
        return
    def load():
        with open(os.path.join(manifest_dir, f"{id}.json")) as f:
            return json.load(f)
    try:
        man = load()
        if man.get("remote_path") == remote:
            return
        if reader is not None:
            try:
                reader.size(man.get("remote_path"))
                return
            except Exception as e:  # noqa: BLE001
                if "status 404" not in str(e):
                    return
            log.warning("%s: the manifest was left on an import that is gone; it follows the row now", id)
            man = load()  # a shorten may have written a new head while the remote was asked
        man["remote_path"] = remote
        from . import ops
        ops.write_manifest(manifest_dir, man)
    except (OSError, ValueError) as e:
        if reader is None or not isinstance(e, FileNotFoundError):  # a row with no manifest has nothing to move
            log.error("%s: the manifest did not follow the new import: %s", id, type(e).__name__)


def ensure_remote(db, row, *, state, reader, importer, manifest_dir, read_nzb):
    """"present", "reimported", "absent" or "unsure". "absent": the import is gone and importing it again
    failed (AltMount cannot make it from the NZB, as when the articles are taken down): no chunk can be
    read, so only the article check can say anything. An AltMount 404 for the row's remote path means
    the import is gone (a database reset, a cleanup): the stored NZB is imported again,
    the size checked, and the row and its manifest are pointed at the new path."""
    remote = row.get("remote_path")
    if not remote:
        return "unsure"
    try:
        reader.size(remote)
    except Exception as e:  # noqa: BLE001
        if "status 404" not in str(e):
            return "unsure"
    else:
        # a manifest write that failed, or a kill after the row was pointed at a new import, left the manifest behind
        _manifest_follows(manifest_dir, row["id"], remote, reader)
        return "present"
    nzb = row.get("nzb_path")
    if not nzb or not os.path.isfile(nzb):
        return "unsure"
    try:
        raw = read_nzb(nzb)
        name = (row.get("release_name") or row.get("title") or "reimport") + " reimport"
        new = importer.import_nzb(raw, name)
        size = reader.size(new)
    except Exception as e:  # noqa: BLE001
        log.error("%s: the import is gone and importing it again failed: %s", row["id"], type(e).__name__)
        return "absent"
    if int(size) != int(row.get("size") or -1):
        log.error("%s: imported again, but the size differs from the row's", row["id"])
        return "unsure"
    if not state.update_if(db, row["id"], row["state"], remote_path=new):
        return "unsure"
    _manifest_follows(manifest_dir, row["id"], new)
    state.log_event(db, row["id"], "remote_reimported", {"reason": "altmount 404"})
    return "reimported"


def _stat_each(stat_nzb, path):
    """{provider: {"status": "ok" | "missing" | "unchecked", "missing_ids": {...} | None, "capped": bool,
    "nzb_bad": bool}} for one NZB; empty when it cannot be asked. A bare status string (an older caller)
    means the ids are not known. ``capped``: the provider lacks more than its list holds."""
    try:
        got = stat_nzb(path)
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(got, dict):
        return {}
    out = {}
    for label, v in got.items():
        if isinstance(v, dict):
            ids = v.get("missing_ids")
            ids = None if ids is None else set(ids)
            n = v.get("missing")
            capped = ids is not None and isinstance(n, int) and n > len(ids)
            out[label] = {"status": v.get("status"), "missing_ids": ids, "capped": capped,
                          "nzb_bad": bool(v.get("nzb_bad"))}
        else:
            out[label] = {"status": v, "missing_ids": None, "capped": False, "nzb_bad": False}
    return out


def _twin_live(row, stat_nzb) -> bool:
    """The same bytes on a second upload (read by a promote when the first copy fails) that is not
    provably dead: its file is there and some provider still has it, or the providers cannot say."""
    for _, tw in twin_pairs(row):
        if tw and os.path.exists(tw):
            got = _stat_each(stat_nzb, tw)
            if not (got and all(v["status"] == "missing" for v in got.values())):
                return True
    return False


_UNSURE = object()
ASK_MAX = 100  # a check lists at most this many missing ids (nntp_stat.check_ids): ids are asked in parts this size


def _ask_again(ids, per, stat_ids):
    """The ids (in parts of ASK_MAX, so no answer is capped) lacking on every provider when asked again:
    a set, empty when each is on some provider; it stops at the first part with one. _UNSURE when a
    provider cannot answer."""
    for i in range(0, len(ids), ASK_MAX):
        part = ids[i:i + ASK_MAX]
        try:
            again = stat_ids(part)
        except Exception:  # noqa: BLE001
            return _UNSURE
        if not isinstance(again, dict) or set(again) != set(per):
            return _UNSURE
        lack = set(part)
        for v in again.values():
            if not isinstance(v, dict) or v.get("status") not in ("ok", "missing"):
                return _UNSURE
            lack &= set(v.get("missing_ids") or ())
        if lack:
            return lack
    return set()


def _missing_everywhere(per, stat_ids, nzb_ids=None):
    """Every provider lacks something. The articles lacking on ALL of them (AltMount reads each
    article from whichever provider has it, so articles lacking on one provider each are readable):
    None when the providers named none (an older caller's bare status), else a set; the candidates are
    asked for again on every provider (a provider that cannot answer: _UNSURE). A provider's list is
    capped: the candidates are the intersection of the full lists, or, when no list is full, every
    article of the NZB (``nzb_ids()``); a capped list never decides alone."""
    sets = [v["missing_ids"] for v in per.values()]
    if any(s is None for s in sets):
        return None
    full = [v["missing_ids"] for v in per.values() if not v.get("capped")]
    capped = len(full) < len(sets)
    if full:
        cand = sorted(set.intersection(*full))
    elif nzb_ids is None or stat_ids is None:
        return _UNSURE
    else:
        try:
            cand = list(dict.fromkeys(nzb_ids()))
        except Exception:  # noqa: BLE001
            return _UNSURE
    if not cand:
        return set()
    if stat_ids is None:
        return _UNSURE if capped else set(cand)
    return _ask_again(cand, per, stat_ids)


def _nzb_ids(path):
    from .nntp_stat import iter_nzb_ids
    return iter_nzb_ids(path)


def confirm(db, row, *, state, reader, importer, manifest_dir, stat_nzb, recheck, read_nzb, stat_ids=None):
    """See the module doc. Never raises. ``stat_nzb(path)`` answers per provider
    ({label: {"status": "ok" | "missing" | "unchecked", "missing_ids": [...]}}); ``stat_ids(ids)`` asks
    the same of a list of message-ids; ``recheck(db, row, offset)`` answers "right", "wrong" or
    "unknown" (a bool is taken as right or wrong)."""
    try:
        got = ensure_remote(db, row, state=state, reader=reader, importer=importer,
                            manifest_dir=manifest_dir, read_nzb=read_nzb)
        # "reimported" falls through: a remote that came back must still pass the STAT, or an upload
        # with a dead article flips the row back to offloaded unexamined
        if got not in ("present", "absent", "reimported"):
            return "unsure"
        per = _stat_each(stat_nzb, row["nzb_path"]) if row.get("nzb_path") else {}
        if any(v["nzb_bad"] for v in per.values()):
            # the NZB on disk does not parse: no article was asked, so nothing says the copy is gone
            log.error("%s: the stored NZB does not parse; the lost copy is judged by a read alone", row["id"])
            state.log_event(db, row["id"], "nzb_corrupt", {"reason": "the stored NZB does not parse"})
            if recheck is None or got == "absent":
                return "unsure"
            out = recheck(db, row, failed_offset(state, db, row))
            return "readable" if (out is True or out == "right") else "unsure"
        vals = {v["status"] for v in per.values()}
        if not per or not vals <= {"ok", "missing"}:
            return "unsure"  # a provider that cannot be asked is never "gone"
        if "ok" not in vals:
            both = _missing_everywhere(per, stat_ids, lambda: _nzb_ids(row["nzb_path"]))
            if both is _UNSURE:
                return "unsure"
            if both is None or both:
                # an article is gone on EVERY provider (the ids the providers agree on, asked again),
                # or the providers named none (an NZB that is not one): lost unless a twin is live
                return "unsure" if _twin_live(row, stat_nzb) else "gone"
            # every article is on some provider: the copy is whole; the chunk read decides
        if recheck is None or got == "absent":
            return "unsure"  # (absent: there is no import to read, so the articles alone cannot clear it)
        out = recheck(db, row, failed_offset(state, db, row))
        if out is True or out == "right":
            return "readable"
        if out is False or out == "wrong":
            return "gone"
        return "unsure"
    except Exception as e:  # noqa: BLE001
        log.error("%s: confirming the lost copy failed: %s", row.get("id"), type(e).__name__)
        return "unsure"
