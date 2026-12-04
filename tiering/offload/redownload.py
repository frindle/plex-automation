"""Automatic re-download of a file whose exact bytes can no longer be rebuilt.

A row is LOST when no copy of the file can be read back any more:

- (a) a promote ended ``state=failed`` because the BLAKE3 of a chunk mismatched on every
  copy (the upload and its twin);
- (b) the nightly check found an article of ``nzb_path`` truly missing on EVERY provider,
  with no live twin, and a second STAT of those ids confirmed it.

Then (only with ``TIERING_APPLY`` and ``TIERING_AUTO_REDOWNLOAD``) the arr is asked for a
new copy: the arr's file record for the dead symlink is deleted, the item is set monitored
and searched. The arr picks the release; nothing here grabs an NZB.

State machine (no new state: the row is ``failed``, the note says where it is):

    offloaded / promoting --(lost)--> failed "lost: re-download pending"
                                  --> failed "lost: re-download requested"   (arr asked)
                                  --> failed "lost: re-downloaded"           (arr has a file)

``register`` releases ``lib_path`` of such a row when a real file shows up there and treats
that file as a normal new ``whole`` row. Tracking of the requests lives in ``kv``
(``redownloads``); rows still waiting for a safe night in ``kv`` (``lost_pending``).

Guards (nothing is deleted, searched or marked if one fails):
- never on a night when a provider could not be asked, or AltMount did not answer;
- at most ``TIERING_REDOWNLOAD_MAX_PER_NIGHT`` rows a night; more lost rows than that is
  ``mass_loss``: act on none, alert, log an event (a wiped account looks like this);
- right before the delete, ``L`` must still be the symlink into the tierfs mount for this
  row's id. Otherwise nothing is done. A real media file is never deleted.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

from .register import ArrError, clean_path, map_path, to_share

log = logging.getLogger("tiering.redownload")

DAY = 86400.0
SEARCH_EVERY = 3 * DAY  # search again after this long with no new file
SEARCH_MAX = 3  # searches in all; the next quiet period raises redownload_stalled
LOST_PREFIX = "lost:"
NOTE_PENDING = "lost: re-download pending"
NOTE_REQUESTED = "lost: re-download requested"
NOTE_DONE = "lost: re-downloaded"
BACKOFF_BASE = 600.0  # after an arr error the row is left alone this long, doubling each time
BACKOFF_CAP = DAY


def is_lost_note(note) -> bool:
    return str(note or "").startswith(LOST_PREFIX)


def _under(path: str, prefix: str) -> bool:
    prefix = prefix.rstrip("/")
    return path == prefix or path.startswith(prefix + "/")


class Arrs:
    """Radarr and Sonarr (several instances of each) for one library path."""

    def __init__(self, radarrs, sonarrs, arr_map=None, disk_map=None):
        self.radarrs = list(radarrs or [])
        self.sonarrs = list(sonarrs or [])
        self.arr_map = list(arr_map or [])
        self.disk_map = list(disk_map or [])

    def _local(self, arr_path) -> str:
        """What register stores for an arr path: the share path."""
        p = map_path(clean_path(str(arr_path)), self.arr_map)
        return clean_path(to_share(p, self.disk_map))

    def find(self, lib_path: str):
        """The arr item that holds this file, or None. Raises ArrError."""
        lib = clean_path(lib_path)
        for i, c in enumerate(self.radarrs):
            for m in c.get("/api/v3/movie") or []:
                f = m.get("movieFile") if isinstance(m, dict) else None
                if f and f.get("path") and self._local(f["path"]) == lib:
                    return {"kind": "radarr", "client": i, "file_id": f.get("id"),
                            "ids": [m["id"]], "title": m.get("title"), "imdb": m.get("imdbId"),
                            "unmonitored": [] if m.get("monitored") else [m["id"]]}
        for i, c in enumerate(self.sonarrs):
            for s in c.get("/api/v3/series") or []:
                sp = s.get("path")
                if sp and not _under(lib, self._local(sp)):
                    continue  # another series' folder: its episodes are not asked for
                eps = c.get("/api/v3/episode", seriesId=s.get("id"), includeEpisodeFile="true")
                hit = [e for e in eps or []
                       if isinstance(e.get("episodeFile"), dict)
                       and e["episodeFile"].get("path")
                       and self._local(e["episodeFile"]["path"]) == lib]
                if hit:
                    return {"kind": "sonarr", "client": i,
                            "file_id": hit[0]["episodeFile"].get("id"),
                            "ids": [e["id"] for e in hit], "title": s.get("title"),
                            "tvdb": s.get("tvdbId"),
                            "episodes": [(e.get("seasonNumber"), e.get("episodeNumber")) for e in hit],
                            "unmonitored": [e["id"] for e in hit if not e.get("monitored")]}
        return None

    def locate(self, row):
        """Where the arrs themselves put the row's media item now, by its identity (never by
        the path it used to have): {"paths": [share paths of its file], "has_file": bool,
        "queued": bool}. None when the row has no identity to ask by. Raises ArrError when an
        arr cannot answer (what an arr did not say is not "no file"). A movie is asked by its
        imdb id, an episode by its series' tvdb id with its season and episode number."""
        kind = row.get("kind")
        out = {"paths": [], "has_file": False, "queued": False,
               "no_file": False,  # no_file: an instance holding the item lists no file for it
               "items": []}  # per instance: {"inst", "item", "folder", "path"} (folder: the
        # item's own folder, the movie's or the series'; path: its file, None when it lists none)
        if kind == "movie" and row.get("imdb_id"):
            for i, c in enumerate(self.radarrs):
                # Radarr v3 ignores an imdbId filter on /movie (it filters by tmdbId only) and answers
                # with the whole library: pick the movie by its own imdbId here.
                for m in c.get("/api/v3/movie") or []:
                    if str(m.get("imdbId") or "").lower() != str(row["imdb_id"]).lower():
                        continue
                    f = m.get("movieFile") if isinstance(m, dict) else None
                    fp = self._local(f["path"]) if f and f.get("path") else None
                    if fp:
                        out["paths"].append(fp)
                    else:
                        out["no_file"] = True
                    out["items"].append({"inst": ("r", i), "item": m.get("id"), "path": fp,
                                         "folder": self._local(m["path"]) if m.get("path") else None})
                    out["has_file"] = out["has_file"] or bool(m.get("hasFile"))
                    if c.get("/api/v3/queue/details", movieId=int(m["id"])):
                        out["queued"] = True
            return out
        if (kind == "episode" and row.get("tvdb_id") and row.get("season") is not None
                and row.get("episode") is not None):
            fid = row.get("arr_file_id")
            for i, c in enumerate(self.sonarrs):
                for sr in c.get("/api/v3/series", tvdbId=str(row["tvdb_id"])) or []:
                    if fid is not None:
                        # the arr's own id of the episode file: it survives a TVDB renumber
                        eps = c.get("/api/v3/episode", seriesId=sr["id"],
                                    includeEpisodeFile="true") or []
                        mine = [e for e in eps if isinstance(e.get("episodeFile"), dict)
                                and str(e["episodeFile"].get("id")) == str(fid)]
                        if not mine:  # the file is gone: by the numbers the row has
                            mine = [e for e in eps if e.get("seasonNumber") == int(row["season"])
                                    and e.get("episodeNumber") == int(row["episode"])]
                    else:
                        eps = c.get("/api/v3/episode", seriesId=sr["id"],
                                    seasonNumber=int(row["season"]), includeEpisodeFile="true")
                        mine = [e for e in eps or [] if e.get("episodeNumber") == int(row["episode"])]
                    for e in mine:
                        f = e.get("episodeFile")
                        fp = self._local(f["path"]) if isinstance(f, dict) and f.get("path") else None
                        if fp:
                            out["paths"].append(fp)
                        else:
                            out["no_file"] = True
                        out["items"].append({"inst": ("s", i), "item": e.get("id"), "path": fp,
                                             "folder": self._local(sr["path"]) if sr.get("path")
                                             else None})
                        out["has_file"] = out["has_file"] or bool(e.get("hasFile"))
                        if c.get("/api/v3/queue/details", seriesId=sr["id"],
                                  episodeIds=int(e["id"])):
                            out["queued"] = True
            return out
        return None

    _IMPORT_STATES = ("importPending", "importBlocked", "importFailed")
    _LIVE_STATES = _IMPORT_STATES + ("importing",)  # not yet final: the arr still has work on it

    def _queue_records(self):
        """Every queue record of every arr as (instance index, kind, record, row key or None)."""
        for i, c in enumerate(self.radarrs):
            for rec in self._queue(c, includeMovie="true"):
                m = rec.get("movie") or {}
                key = ("movie", str(m["imdbId"]).lower()) if m.get("imdbId") else None
                yield ("r", i), "movie", rec, key
        for i, c in enumerate(self.sonarrs):
            for rec in self._queue(c, includeSeries="true", includeEpisode="true"):
                sr, ep = rec.get("series") or {}, rec.get("episode") or {}
                key = None
                if sr.get("tvdbId") and ep.get("seasonNumber") is not None \
                        and ep.get("episodeNumber") is not None:
                    key = ("episode", str(sr["tvdbId"]), int(ep["seasonNumber"]),
                           int(ep["episodeNumber"]))
                yield ("s", i), "episode", rec, key

    @staticmethod
    def _ident(client) -> str:
        """The client's stable instance name (ArrClient.ident), or "" when it has none."""
        f = getattr(client, "ident", None)
        try:
            return str(f()) if callable(f) else ""
        except Exception:  # noqa: BLE001
            return ""

    def ident(self, inst) -> str:
        """The stable name of the instance `inst` ("r"/"s", index) names in THIS process."""
        cs = self.radarrs if inst[0] == "r" else self.sonarrs
        return self._ident(cs[inst[1]]) if 0 <= inst[1] < len(cs) else ""

    def queued_keys(self) -> set:
        """The items with any entry in an arr's queue (a grab on its way, a download, an import
        waiting), as row keys: one read of each queue. Raises ArrError when an arr cannot answer."""
        return {key for _inst, _k, _rec, key in self._queue_records() if key is not None}

    def import_waiting(self) -> list:
        """The finished downloads waiting in an arr's queue to be imported (an upgrade that is
        about to replace a file): a list of {"inst", "ident", "key", "item", "dl", "state", "path",
        "folder"}. `key` is ("movie", imdb) or ("episode", tvdb, season, episode); `inst` names the
        arr instance in this process and `ident` across restarts (ArrClient.ident), `item` its
        movie or episode id, `dl` the download id (or "<ident>:<item>"), `path` the local path of
        the file THAT instance has for the item now (None when it has none or the lookup failed)
        and `folder` the item's folder there (the movie's, or the series'). Raises ArrError when
        an arr cannot answer the queue."""
        out, files = [], {}
        for inst, kind, rec, key in self._queue_records():
            if rec.get("trackedDownloadState") not in self._LIVE_STATES or key is None:
                continue
            item = rec.get("movieId") if kind == "movie" else rec.get("episodeId")
            ident = self.ident(inst)
            path = folder = None
            if item is not None:
                if (inst, item) not in files:
                    _st, p, fo = self.item_state(inst, kind, item)
                    files[(inst, item)] = (p, fo)
                path, folder = files[(inst, item)]
            out.append({"inst": inst, "ident": ident, "key": key, "item": item,
                        "state": rec["trackedDownloadState"],
                        "dl": str(rec.get("downloadId") or f"{inst[0]}:{ident}:{item}"),
                        "path": path, "folder": folder})
        return out

    def item_file(self, inst, kind, item):
        """The local path of the file ONE arr instance holds for one item, or None."""
        return self.item_state(inst, kind, item)[1]

    def item_state(self, inst, kind, item, ident=None, key=None):
        """What ONE arr instance says about one of its items: (state, local file path or None,
        local folder of the item or None). state is "file" (it lists a file), "nofile" (the item
        exists and lists no file), "gone" (the instance answered 404 for the item itself: it was
        deleted), "unknown" (no answer, any other error) or "mismatch": no configured instance has
        the name `ident` any more, or its item `item` is not the title `key` names. A stored
        instance index or item id is never trusted alone: a reordered or changed URL list makes the
        same index another instance, whose item of the same id is another title. With `ident`
        None, `inst` is the instance at that index in this process (a lookup made just now)."""
        cs = self.radarrs if kind == "movie" else self.sonarrs
        if ident is None:
            c = cs[inst[1]] if 0 <= inst[1] < len(cs) else None
        else:
            c = next((x for x in cs if self._ident(x) == ident), None) if ident else None
        if c is None:
            return "mismatch", None, None
        try:
            if kind == "movie":
                obj = c.get(f"/api/v3/movie/{int(item)}")
                if not isinstance(obj, dict):
                    return "unknown", None, None
                f, folder = obj.get("movieFile"), obj.get("path")
                if key is not None and str(obj.get("imdbId") or "").lower() != str(key[1]).lower():
                    return "mismatch", None, None
            else:
                obj = c.get(f"/api/v3/episode/{int(item)}", includeEpisodeFile="true")
                if not isinstance(obj, dict):
                    return "unknown", None, None
                f = obj.get("episodeFile")
                sr = obj.get("series")
                if not isinstance(sr, dict) and obj.get("seriesId") is not None:
                    sr = c.get(f"/api/v3/series/{int(obj['seriesId'])}")
                sr = sr if isinstance(sr, dict) else {}
                folder = sr.get("path")
                if key is not None and (
                        str(sr.get("tvdbId") or "") != str(key[1])
                        or obj.get("seasonNumber") != int(key[2])
                        or obj.get("episodeNumber") != int(key[3])):
                    return "mismatch", None, None
        except ArrError as e:
            return ("gone", None, None) if "status 404" in str(e) else ("unknown", None, None)
        except Exception:  # noqa: BLE001  # no answer: nothing is concluded
            return "unknown", None, None
        folder = self._local(folder) if folder else None
        if isinstance(f, dict) and f.get("path"):
            return "file", self._local(f["path"]), folder
        return "nofile", None, folder

    @staticmethod
    def _queue(client, **params) -> list:
        page = client.get("/api/v3/queue", pageSize=1000, **params)
        recs = page.get("records") if isinstance(page, dict) else page
        return [r for r in recs or [] if isinstance(r, dict)]

    @staticmethod
    def identity_mismatch(item, row) -> str:
        """Why the arr item found by path is not this row's title, or "". Only an id both sides
        have is compared (an arr or a row without one says nothing): a movie by imdb id, an
        episode by its series' tvdb id and its season and episode number."""
        def differs(a, b):
            return a not in (None, "") and b not in (None, "") and str(a).lower() != str(b).lower()
        if item["kind"] == "radarr":
            return "imdb id differs" if differs(item.get("imdb"), row.get("imdb_id")) else ""
        if differs(item.get("tvdb"), row.get("tvdb_id")):
            return "tvdb id differs"
        if item.get("file_id") is not None and row.get("arr_file_id") is not None \
                and str(item["file_id"]) == str(row["arr_file_id"]):
            return ""  # the very file record the row was made from: a renumber moves no file
        sn, ep = row.get("season"), row.get("episode")
        if sn is not None and ep is not None and item.get("episodes") \
                and (int(sn), int(ep)) not in [(a, b) for a, b in item["episodes"]]:
            return "season or episode differs"
        return ""

    def _client(self, item):
        pool = self.radarrs if item["kind"] == "radarr" else self.sonarrs
        try:
            return pool[item["client"]]
        except IndexError:
            raise ArrError("arr instance gone") from None

    def delete_file(self, item) -> None:
        """Delete the arr's file record (the arr removes the dead symlink with it)."""
        if item.get("file_id") is None:
            raise ArrError("no file id")
        path = "/api/v3/moviefile/" if item["kind"] == "radarr" else "/api/v3/episodefile/"
        self._client(item).delete(f"{path}{int(item['file_id'])}")

    def file_gone(self, item) -> bool:
        """True only when the arr itself answers 404 for the file record (it is already gone)."""
        path = "/api/v3/moviefile/" if item["kind"] == "radarr" else "/api/v3/episodefile/"
        try:
            self._client(item).get(f"{path}{int(item['file_id'])}")
        except ArrError as e:
            return "status 404" in str(e)
        return False

    def ensure_monitored(self, item) -> list:
        """Set the items (only these) monitored; returns the ids that were changed."""
        c = self._client(item)
        base = "/api/v3/movie/" if item["kind"] == "radarr" else "/api/v3/episode/"
        changed = []
        for iid in item.get("ids", []):
            cur = c.get(f"{base}{int(iid)}")
            if isinstance(cur, dict) and not cur.get("monitored"):
                cur["monitored"] = True
                c.put(f"{base}{int(iid)}", cur)
                changed.append(iid)
        return changed

    def search(self, item) -> None:
        c = self._client(item)
        ids = [int(i) for i in item["ids"]]
        if item["kind"] == "radarr":
            c.post("/api/v3/command", {"name": "MoviesSearch", "movieIds": ids})
        else:
            c.post("/api/v3/command", {"name": "EpisodeSearch", "episodeIds": ids})

    def has_file(self, item) -> bool:
        c = self._client(item)
        base = "/api/v3/movie/" if item["kind"] == "radarr" else "/api/v3/episode/"
        ids = item.get("ids") or []
        return bool(ids) and all(bool((c.get(f"{base}{int(i)}") or {}).get("hasFile"))
                                 for i in ids)


class Redownload:
    """The nightly orchestrator. All callables are the runner's; nothing here touches disk.

    ``l_ok(row)``: L is the symlink into the tierfs mount for this row's id (strict).
    ``busy(id)``: a promote or demote of the row is running. ``healthy()``: AltMount answers.
    ``alert(kind, id, **detail)``: the runner's alert.
    """

    def __init__(self, *, state, arrs, l_ok, busy, healthy, alert, kv_get, kv_set,
                 enabled=True, max_per_night=3, clock=time.time, detach_l=None):
        self.state, self.arrs = state, arrs
        # detach_l(row) -> restore() or None: remove L (the tierfs symlink) so the arr has no file to
        # move to its recycle bin; restore() puts it back. None: not available.
        self.detach_l = detach_l
        self.l_ok, self.busy, self.healthy, self.alert = l_ok, busy, healthy, alert
        self.kv_get, self.kv_set = kv_get, kv_set
        self.enabled, self.max_per_night, self.clock = enabled, max(1, int(max_per_night)), clock
        # the weekly thread (process) and the runner's main loop (retry_pending, mark_lost) both reach
        # run_pending; one at a time, so a row is acted on once
        self._lock = threading.RLock()

    # ---- kv helpers

    def pending(self, db) -> dict:
        return dict(self.kv_get(db, "lost_pending", {}) or {})

    def _save_pending(self, db, p):
        self.kv_set(db, "lost_pending", p)

    def _tracked(self, db) -> dict:
        return dict(self.kv_get(db, "redownloads", {}) or {})

    def _once(self, db, kind, id, **detail):
        """Alert once per (kind, id), ever (kept in kv)."""
        seen = set(self.kv_get(db, "redownload_alerted", []) or [])
        key = f"{kind}:{id}"
        if key in seen:
            return
        seen.add(key)
        self.kv_set(db, "redownload_alerted", sorted(seen))
        self.alert(kind, id, **detail)

    @staticmethod
    def _day(now) -> str:
        return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")

    # ---- entry points

    def mark_lost(self, db, id, kind, why):
        with self._lock:
            return self._mark_lost(db, id, kind, why)

    def _mark_lost(self, db, id, kind, why):
        """Note that a row is lost; it is acted on at the next night that passes the guards.
        Returns True when the row was newly marked."""
        row = self.state.get(db, id)
        if row is None or row["state"] not in ("offloaded", "promoting", "failed"):
            return False
        p = self.pending(db)
        if id in p:
            return False
        p[id] = {"kind": kind, "since": self.clock()}
        self._save_pending(db, p)
        self.state.log_event(db, id, "lost_exact_file", {"how": kind, "why": why})
        if row["state"] == "failed" and not is_lost_note(row.get("restore_note")):
            self.state.update_if(db, id, "failed",
                                 restore_note=f"{NOTE_PENDING}; {row.get('restore_note') or why}")
        return True

    def process(self, db, lost, info, now=None):
        with self._lock:
            return self._process(db, lost, info, now)

    def _process(self, db, lost, info, now=None):
        """Called once by the nightly check: ``lost`` are the rows it just confirmed (b),
        ``info`` says whether a provider could not be asked. Does the tracking, then, when
        every guard passes, the acting."""
        now = self.clock() if now is None else now
        p = self.pending(db)
        for lr in lost:
            row = self.state.get(db, lr["id"])
            if row is not None and lr["id"] not in p:
                p[lr["id"]] = {"kind": "b", "since": now}
        if p != self.pending(db):
            self._save_pending(db, p)
        if not self.enabled:
            for id in p:
                self._once(db, "lost_file", id, reason="auto re-download is off")
            return
        try:
            self.track(db, now)
        except Exception as e:  # noqa: BLE001
            log.error("redownload tracking failed: %s", type(e).__name__)
        why = self._guard(info)
        if why:
            if p:
                log.warning("redownload: %d lost row(s) wait: %s", len(p), why)
            return
        self.kv_set(db, "redownload_guard_day", self._day(now))
        self.run_pending(db, now)

    def _guard(self, info) -> str:
        if info.get("provider_trouble"):
            return "a provider could not be asked tonight"
        try:
            if not self.healthy():
                return "AltMount did not answer"
        except Exception:  # noqa: BLE001
            return "AltMount did not answer"
        if self.arrs is None:
            return "no arr is configured"
        return ""

    def retry_pending(self, db, now=None):
        with self._lock:
            return self._retry_pending(db, now)

    def _retry_pending(self, db, now=None):
        """Each runner pass: rows deferred earlier (a promote was running) are acted on once
        it stops, but only on a night that already passed the guards."""
        now = self.clock() if now is None else now
        if not self.enabled or self.kv_get(db, "redownload_guard_day") != self._day(now):
            return
        if self.pending(db):
            self.run_pending(db, now)

    def reset(self, db):
        """Forget the pending list and tonight's mass-loss mark (the --reset-redownload flag). Rows are not
        touched: a row still lost is marked again by the next nightly check. Returns how many were pending."""
        with self._lock:
            n = len(self.pending(db))
            self._save_pending(db, {})
            self.kv_set(db, "redownload_night", {})
            self.kv_set(db, "redownload_backoff", {})
            return n

    # ---- acting

    def _valid(self, row) -> bool:
        if row is None:
            return False
        if row["state"] in ("offloaded", "promoting"):
            return True
        return row["state"] == "failed" and is_lost_note(row.get("restore_note"))

    def _save_unacted(self, db, acted):
        """Save the stored list minus the rows this pass already acted on or dropped. Built from what is stored
        now, not from the list read at the start: a row marked meanwhile stays, an acted one never comes back."""
        self._save_pending(db, {k: v for k, v in self.pending(db).items() if k not in acted})

    def run_pending(self, db, now):
        with self._lock:
            return self._run_pending(db, now)

    def _run_pending(self, db, now):
        p = self.pending(db)
        acted = set()
        for id in list(p):
            if not self._valid(self.state.get(db, id)):
                p.pop(id)
                acted.add(id)
        self._save_unacted(db, acted)
        if not p:
            return
        day = self._day(now)
        night = self.kv_get(db, "redownload_night", {}) or {}
        if night.get("day") != day:
            night = {"day": day, "n": 0}
        if len(p) > self.max_per_night:
            if night.get("mass") != day:
                night["mass"] = day
                self.kv_set(db, "redownload_night", night)
                self.alert("mass_loss", "-", lost=len(p), limit=self.max_per_night)
                for id in sorted(p):
                    self.state.log_event(db, id, "mass_loss", {"lost": len(p)})
            log.error("redownload: %d rows lost (limit %d a night); acting on none. To act on them, set "
                      "TIERING_REDOWNLOAD_MAX_PER_NIGHT to at least %d and restart; to forget the list "
                      "(the next nightly check marks again what is still lost) run the runner once with "
                      "--reset-redownload", len(p), self.max_per_night, len(p))
            return
        for id in sorted(p):
            if night["n"] >= self.max_per_night:
                break
            res = self._act(db, id, now)
            if res == "requested":
                night["n"] += 1
            if res in ("requested", "dropped"):
                p.pop(id, None)
                acted.add(id)
            self.kv_set(db, "redownload_night", night)
            self._save_unacted(db, acted)

    def _act(self, db, id, now) -> str:
        """requested, dropped (nothing to do for this row any more) or wait."""
        row = self.state.get(db, id)
        if not self._valid(row):
            return "dropped"
        if self.busy(id):
            return "wait"
        if now < float((self._backoff(db).get(id) or {}).get("next") or 0):
            return "wait"  # an arr error: not again before its back-off ends
        if not self.l_ok(row):
            self.state.log_event(db, id, "redownload_skipped",
                                 {"reason": "L is not the tierfs symlink for this row"})
            log.warning("redownload %s: L is not the tierfs symlink for this row; nothing done",
                        id)
            return "dropped"
        try:
            item = self.arrs.find(row.get("lib_path") or "")
        except ArrError as e:
            return self._arr_failed(db, id, f"arr lookup: {e}", now)
        if item is None:
            self.state.log_event(db, id, "redownload_skipped", {"reason": "no arr item has it"})
            self._once(db, "redownload_failed", id, reason="no arr item holds this file")
            return "wait"
        # right before the delete: L again, and the row (the symlink may have changed
        # while the arr was asked)
        row = self.state.get(db, id)
        if not self._valid(row) or not self.l_ok(row):
            self.state.log_event(db, id, "redownload_skipped",
                                 {"reason": "L changed during the lookup"})
            return "dropped"
        bad = self.arrs.identity_mismatch(item, row)
        if bad:  # the path matched but the arr's title is not the row's: delete nothing
            n, delay = self._bump(db, id, now)  # the same back-off as an arr error: one event a window
            self.state.log_event(db, id, "redownload_skipped",
                                 {"reason": f"arr item mismatch: {bad}", "try": n, "retry_in_s": delay})
            self._once(db, "redownload_failed", id, reason=f"arr item mismatch: {bad}")
            log.error("redownload %s: the arr item at this path is another title (%s); nothing deleted", id, bad)
            return "wait"
        if row["state"] != "failed":
            if not self.state.update_if(db, id, row["state"], state="failed",
                                        restore_note=NOTE_PENDING):
                return "wait"
        try:
            self._delete_file(db, id, row, item)
        except ArrError as e:
            # the file record already gone (a 404, or a 500 for a record the arr no longer has) is what
            # the delete wanted: go on to the search
            try:
                gone = "status 404" in str(e) or self.arrs.file_gone(item)
            except ArrError:
                gone = False
            if not gone:
                return self._arr_failed(db, id, f"arr delete: {e}", now)
            self.state.log_event(db, id, "redownload_file_already_gone", {"reason": str(e)})
            # the arr's delete would have removed L; here nothing did, and a dead symlink at the path would make
            # the import land beside it or fail on the name. The row is lost anyway: L is not put back.
            if self.detach_l is not None:
                try:
                    self.detach_l(row)
                except OSError as oe:
                    log.error("redownload %s: could not detach L: %s", id, oe)
        self._backoff_clear(db, id)
        ent = {**item, "searches": 0, "last_search": None, "requested_ts": now,
               "stalled": False}
        tracked = self._tracked(db)
        tracked[id] = ent
        self.kv_set(db, "redownloads", tracked)
        self.state.log_event(db, id, "redownload_requested",
                             {"title": item.get("title"), "kind": item["kind"]})
        self.state.update_if(db, id, "failed", restore_note=NOTE_REQUESTED)
        self._search_step(db, id, ent, now)
        tracked[id] = ent
        self.kv_set(db, "redownloads", tracked)
        self.alert("redownload_requested", id, title=item.get("title"), arr=item["kind"])
        return "requested"

    def _delete_file(self, db, id, row, item) -> None:
        """Delete the arr's file record. An arr with a recycle bin tries to move the file and answers
        500 when it cannot (the bin is on another or a read-only filesystem, and L is a symlink into
        the tierfs mount). Then L is detached (the arr has no file left to recycle) and the delete is
        tried once more; if it fails again, L is put back."""
        try:
            self.arrs.delete_file(item)
            return
        except ArrError as first:
            if self.detach_l is None or "status 500" not in str(first):
                raise
            restore = self.detach_l(row)
            if restore is None:
                raise
            log.warning("redownload %s: arr delete failed (%s); retrying with L detached", id, first)
            self.state.log_event(db, id, "redownload_detach_retry", {"reason": str(first)})
        try:
            self.arrs.delete_file(item)
        except ArrError:
            try:
                restore()
            except OSError as e:
                log.error("redownload %s: could not put L back: %s", id, e)
            raise

    def _backoff(self, db) -> dict:
        return dict(self.kv_get(db, "redownload_backoff", {}) or {})

    def _backoff_clear(self, db, id) -> None:
        b = self._backoff(db)
        if b.pop(id, None) is not None:
            self.kv_set(db, "redownload_backoff", b)

    def _bump(self, db, id, now) -> tuple:
        """Record one more failed try for the row: it is left alone for 10 min, doubling to a day."""
        b = self._backoff(db)
        n = int((b.get(id) or {}).get("n") or 0) + 1
        delay = min(BACKOFF_BASE * 2 ** (n - 1), BACKOFF_CAP)
        b[id] = {"n": n, "next": now + delay}
        self.kv_set(db, "redownload_backoff", b)
        return n, delay

    def _arr_failed(self, db, id, reason, now=None) -> str:
        now = self.clock() if now is None else now
        n, delay = self._bump(db, id, now)
        log.error("redownload %s: %s (try %d, next in %d min)", id, reason, n, delay // 60)
        self.state.log_event(db, id, "redownload_error", {"reason": reason, "try": n, "retry_in_s": delay})
        self._once(db, "redownload_failed", id, reason=reason)
        return "wait"

    def _search_step(self, db, id, ent, now) -> bool:
        """Monitor the item if it is not, then search. Updates ent. True when searched."""
        try:
            changed = self.arrs.ensure_monitored(ent)
            if changed:
                self.state.log_event(db, id, "redownload_monitored", {"ids": len(changed)})
            self.arrs.search(ent)
        except ArrError as e:
            self.state.log_event(db, id, "redownload_error", {"reason": f"search: {e}"})
            log.error("redownload %s: search failed: %s", id, e)
            return False
        ent["searches"] = int(ent.get("searches") or 0) + 1
        ent["last_search"] = now
        return True

    def track(self, db, now):
        """Every night: has the arr a file again? Search again after 3 days without one;
        after 3 searches raise redownload_stalled (once)."""
        tracked = self._tracked(db)
        for id, ent in list(tracked.items()):
            try:
                has = self.arrs.has_file(ent) if self.arrs is not None else False
            except ArrError:
                continue
            if has:
                self.state.log_event(db, id, "redownload_done", {})
                row = self.state.get(db, id)
                if row and row["state"] == "failed" and is_lost_note(row.get("restore_note")):
                    self.state.update_if(db, id, "failed", restore_note=NOTE_DONE)
                self.alert("redownload_done", id, title=ent.get("title"))
                tracked.pop(id)
                continue
            last = ent.get("last_search")
            if last is None or now - float(last) >= SEARCH_EVERY:
                if int(ent.get("searches") or 0) >= SEARCH_MAX:
                    if not ent.get("stalled"):
                        ent["stalled"] = True
                        self.state.log_event(db, id, "redownload_stalled",
                                             {"searches": ent["searches"]})
                        self.alert("redownload_stalled", id, title=ent.get("title"),
                                   searches=ent["searches"])
                elif self.arrs is not None:
                    self._search_step(db, id, ent, now)
        self.kv_set(db, "redownloads", tracked)
