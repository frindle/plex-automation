"""Independent confirmation that a lost row's exact copy is really gone.

One failed promote is never proof. ``confirm`` is what the re-download flow asks before it
acts on a row, and it answers from evidence the promote did not use:

1. AltMount still has the import (a 404 on the remote path is a lost import, not a lost
   file): it is imported again from the stored NZB and the row's remote path follows.
2. Every article of the exact NZB is asked for (STAT) on every provider. A provider that
   cannot be asked is "unsure", never "gone".
3. With every article present, the chunk that failed is read again, after the pauses the
   caller's recheck waits out.

``"readable"``: the copy is fine (or was just imported again): nothing is lost.
``"gone"``: articles are missing on every provider, or the chunk still reads wrong.
``"unsure"``: nothing can be said; the caller waits.
"""
from __future__ import annotations

import json
import logging
import os

log = logging.getLogger("tiering.lostcheck")


def failed_offset(state, db, row):
    """The offset of the chunk the last failed promote stopped on (its ``failed`` event), or
    the first byte of the middle when there is none (a read error names no chunk)."""
    try:
        for ev in reversed(state.events(db, row["id"])):
            if ev.get("kind") == "failed" and isinstance(ev.get("detail"), dict) \
                    and ev["detail"].get("offset") is not None:
                return int(ev["detail"]["offset"])
    except Exception:  # noqa: BLE001
        pass
    return int(row.get("head_len") or 0)


def ensure_remote(db, row, *, state, reader, importer, manifest_dir, read_nzb):
    """"present", "reimported" or "unsure". An AltMount 404 for the row's remote path means
    the import is gone (a database reset, a cleanup): the stored NZB is imported again,
    the size checked, and the row and its manifest are pointed at the new path."""
    remote = row.get("remote_path")
    if not remote:
        return "unsure"
    try:
        reader.size(remote)
        return "present"
    except Exception as e:  # noqa: BLE001
        if "status 404" not in str(e):
            return "unsure"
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
        return "unsure"
    if int(size) != int(row.get("size") or -1):
        log.error("%s: imported again, but the size differs from the row's", row["id"])
        return "unsure"
    if not state.update_if(db, row["id"], row["state"], remote_path=new):
        return "unsure"
    if manifest_dir:
        mpath = os.path.join(manifest_dir, f"{row['id']}.json")
        try:
            with open(mpath) as f:
                man = json.load(f)
            man["remote_path"] = new
            from . import ops
            ops.write_manifest(manifest_dir, man)
        except (OSError, ValueError) as e:
            log.error("%s: the manifest did not follow the new import: %s", row["id"], type(e).__name__)
    state.log_event(db, row["id"], "remote_reimported", {"reason": "altmount 404"})
    return "reimported"


def _stat_each(stat_nzb, path):
    """{provider: "ok" | "missing" | "unchecked"} for one NZB; every provider unchecked when it cannot be asked."""
    try:
        got = stat_nzb(path)
    except Exception:  # noqa: BLE001
        return {}
    return dict(got) if isinstance(got, dict) else {}


def _twin_live(row, stat_nzb) -> bool:
    """The same bytes on a second upload (read by a promote when the first copy fails) that is not
    provably dead: its file is there and some provider still has it, or the providers cannot say."""
    tw = row.get("twin_nzb_path")
    if not tw or not os.path.exists(tw):
        return False
    got = _stat_each(stat_nzb, tw)
    return not (got and all(v == "missing" for v in got.values()))


def confirm(db, row, *, state, reader, importer, manifest_dir, stat_nzb, recheck, read_nzb):
    """See the module doc. Never raises. ``stat_nzb(path)`` answers per provider
    ({label: "ok" | "missing" | "unchecked"}); ``recheck(db, row, offset)`` answers "right", "wrong"
    or "unknown" (a bool is taken as right or wrong)."""
    try:
        got = ensure_remote(db, row, state=state, reader=reader, importer=importer,
                            manifest_dir=manifest_dir, read_nzb=read_nzb)
        if got == "reimported":
            return "readable"
        if got != "present":
            return "unsure"
        per = _stat_each(stat_nzb, row["nzb_path"]) if row.get("nzb_path") else {}
        vals = set(per.values())
        if not per or "unchecked" in vals or not vals <= {"ok", "missing"}:
            return "unsure"  # a provider that cannot be asked is never "gone"
        if vals == {"missing"}:
            # an article is gone on EVERY provider (as weekly.py decides): lost unless a twin is live
            return "unsure" if _twin_live(row, stat_nzb) else "gone"
        if recheck is None:
            return "unsure"
        out = recheck(db, row, failed_offset(state, db, row))
        if out is True or out == "right":
            return "readable"
        if out is False or out == "wrong":
            return "gone"
        return "unsure"
    except Exception as e:  # noqa: BLE001
        log.error("%s: confirming the lost copy failed: %s", row.get("id"), type(e).__name__)
        return "unsure"
