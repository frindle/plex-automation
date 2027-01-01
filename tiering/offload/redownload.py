"""Automatic re-download of a file whose exact bytes can no longer be rebuilt.

A row is LOST when no copy of the file can be read back any more:

- (a) a promote ended ``state=failed`` because the BLAKE3 of a chunk mismatched on every
  copy (the upload and its twin);
- (b) the nightly check found an article of ``nzb_path`` truly missing on EVERY provider,
  with no live twin, and a second STAT of those ids confirmed it.

Then (only with ``TIERING_APPLY`` and ``TIERING_AUTO_REDOWNLOAD``) the row is confirmed again
(lostcheck: one provider-by-provider look is never proof), and a way back is taken: the restore
path when the row has one (verified before anything is swapped), else the arr is asked for a new
copy: the arr's file record for the dead symlink is deleted, the item is set monitored and
searched. The arr picks the release; nothing here grabs an NZB.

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
- the replacement's size is booked in the day's limit for new copies before the request (``room``); with no room
  left the row waits, unless somebody opened or played it (``asked``);
- a row with a restore path (``nzb_path2`` on disk: its first backup) is swapped to a backup first, inside
  the day's limit for new copies; the whole file is never fetched here, as nobody waits for a picture. A swap
  that is only put off is tried again; one that fails leaves the confirmed row to the arr guards below until its
  back-off (an hour) ends, so a loss is not left missing meanwhile, and after 3 tries for good;
- before the delete the arr must list at least one release for the item (``/api/v3/release``) that it
  does not reject and that is not the dead one: no such release, no delete (an arr that cannot answer
  is no answer either);
- a row whose L is gone asks the arr first: a file for the title under another name, or no item for it,
  lets the row go (terminal note) without a restore; a confirmed row no arr item holds is let go after
  ``NO_ITEM_TRIES`` tries with one alert;
- the full-NZB confirm is not run every pass: not before the second look is due, not while a restore of
  the row runs, once a day when there is no night to delete on, and an answer
  that stays "unsure" is asked again 10 min later, doubling to a day;
- a copy that reads right again gets a missing L back only after the same arr question; a file of
  another at L (an import, a user's copy) ends the row's lost flow (``NOTE_L_OTHER``), nothing restored
  or deleted;
- the tracking entry is written BEFORE the delete, so a crash after it still ends in a search;
- the delete and the row changes are made while holding the row's id lock (the one promote and restore
  hold), so a promote that started meanwhile is never raced;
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
ASKED_TTL = 3600.0  # somebody who opened or played a file this long ago still waits for it: no day's limit, whole when its copy is bad
CONFIRM_DELAY = 3600.0  # a lost verdict must hold twice, this far apart, before anything is deleted
NOTE_NO_ITEM = "lost: no arr item; nothing deleted"
NOTE_REPLACED = "lost: the arr already has another file; nothing deleted"
NOTE_L_OTHER = "lost: another file is at L; nothing deleted"
# a row with one of these is not marked lost again, and leaves the pending list
TERMINAL_NOTES = (NOTE_DONE, NOTE_NO_ITEM, NOTE_REPLACED, NOTE_L_OTHER)
NO_ITEM_TRIES = 5  # a confirmed row no arr item holds is let go after this many tries (10 min doubling)
RESTORE_STALE = 6 * 3600.0  # a restore started this long ago with no word back is started again


def held(e) -> bool:
    """A pending row that waits for nothing but room in the day's limit for new copies."""
    return bool(e.get("needs") or e.get("too_big"))


def still_asked(e, now) -> bool:
    """Somebody opened or played the file of this row within ASKED_TTL."""
    return now - float(e.get("asked") or 0) < ASKED_TTL


def waiting(db) -> int:
    """Bytes that lost files wait for in the day's limit: a swap for a better copy leaves them free."""
    from . import state as st
    return sum(int(e.get("needs") or 0) for k in ("lost_pending", "redownloads")
               for e in (st.kv_get(db, k, {}) or {}).values() if not e.get("stalled"))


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
                    return {"kind": "radarr", "client": i, "ident": self._ident(c), "file_id": f.get("id"),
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
                    return {"kind": "sonarr", "client": i, "ident": self._ident(c),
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

    def by_identity(self, row):
        """The arr item for the row's title by its ids (never by path), as `find` returns it but with
        the file record it has now (file_id None when it has none). None when there is no such item or
        the row has no identity. Raises ArrError."""
        kind = row.get("kind")
        if kind == "movie" and row.get("imdb_id"):
            for i, c in enumerate(self.radarrs):
                for m in c.get("/api/v3/movie") or []:
                    if str(m.get("imdbId") or "").lower() != str(row["imdb_id"]).lower():
                        continue
                    f = m.get("movieFile") if isinstance(m.get("movieFile"), dict) else None
                    return {"kind": "radarr", "client": i, "ident": self._ident(c),
                            "file_id": f.get("id") if f else None,
                            "ids": [m["id"]], "title": m.get("title"), "imdb": m.get("imdbId"),
                            "unmonitored": [] if m.get("monitored") else [m["id"]]}
        if (kind == "episode" and row.get("tvdb_id") and row.get("season") is not None
                and row.get("episode") is not None):
            for i, c in enumerate(self.sonarrs):
                for sr in c.get("/api/v3/series", tvdbId=str(row["tvdb_id"])) or []:
                    for e in c.get("/api/v3/episode", seriesId=sr["id"], seasonNumber=int(row["season"]),
                                   includeEpisodeFile="true") or []:
                        if e.get("episodeNumber") != int(row["episode"]):
                            continue
                        f = e.get("episodeFile") if isinstance(e.get("episodeFile"), dict) else None
                        return {"kind": "sonarr", "client": i, "ident": self._ident(c),
                                "file_id": f.get("id") if f else None,
                                "ids": [e["id"]], "title": sr.get("title"), "tvdb": sr.get("tvdbId"),
                                "episodes": [(e.get("seasonNumber"), e.get("episodeNumber"))],
                                "unmonitored": [] if e.get("monitored") else [e["id"]]}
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
        """Why the arr item found by path is not this row's title, or "". Strict: both sides must
        have the id and it must match (an item or a row without one proves nothing, so nothing is
        deleted): a movie by imdb id, an episode by its series' tvdb id and its season and episode."""
        def have(a):
            return a not in (None, "")

        def differs(a, b):
            return str(a).lower() != str(b).lower()
        if item["kind"] == "radarr":
            if not have(item.get("imdb")) or not have(row.get("imdb_id")):
                return "no imdb id to compare"
            return "imdb id differs" if differs(item["imdb"], row["imdb_id"]) else ""
        if not have(item.get("tvdb")) or not have(row.get("tvdb_id")):
            return "no tvdb id to compare"
        if differs(item["tvdb"], row["tvdb_id"]):
            return "tvdb id differs"
        if item.get("file_id") is not None and row.get("arr_file_id") is not None \
                and str(item["file_id"]) == str(row["arr_file_id"]):
            return ""  # the very file record the row was made from: a renumber moves no file
        sn, ep = row.get("season"), row.get("episode")
        if sn is None or ep is None or not item.get("episodes"):
            return "no season or episode to compare"
        if (int(sn), int(ep)) not in [(a, b) for a, b in item["episodes"]]:
            return "season or episode differs"
        return ""

    def _client(self, item):
        pool = self.radarrs if item["kind"] == "radarr" else self.sonarrs
        if item.get("ident"):
            # a tracked item is used for days and across restarts: the instance by its stable name,
            # never by an index that a reordered or changed URL list gives to another instance
            c = next((x for x in pool if self._ident(x) == item["ident"]), None)
            if c is None:
                raise ArrError("arr instance gone")
            return c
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
        """True when the arr itself answers 404 for the file record (it is gone), False when it
        answers with the record. Raises ArrError when it cannot say."""
        path = "/api/v3/moviefile/" if item["kind"] == "radarr" else "/api/v3/episodefile/"
        try:
            self._client(item).get(f"{path}{int(item['file_id'])}")
        except ArrError as e:
            if "status 404" in str(e):
                return True
            raise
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

    def releases(self, item, row=None) -> int:
        """How many releases the arr offers as a replacement for the item (the fewest over its
        episodes), before anything is deleted; ``item["release_size"]`` becomes the size of those the arr takes (the
        first it lists per episode, 0 unknown). Only a release the arr does not reject counts, and not
        the dead one itself (its guid, or its release name, is the row's). 0 means there is nothing to
        grab. Raises ArrError when the arr cannot answer."""
        c = self._client(item)
        key = "movieId" if item["kind"] == "radarr" else "episodeId"
        ids = [int(i) for i in item.get("ids") or []]
        if not ids:
            return 0
        row = row or {}
        dead_guid = str(row.get("guid") or "").lower()
        dead_name = str(row.get("release_name") or "").lower()
        n, sizes = None, {}
        for i in ids:
            got = c.get("/api/v3/release", **{key: i})
            k = 0
            for r in got if isinstance(got, list) else []:
                if not isinstance(r, dict) or r.get("rejected") is not False:
                    continue  # rejected, or an answer that does not say: not a way back
                if dead_guid and str(r.get("guid") or "").lower() == dead_guid:
                    continue
                if dead_name and str(r.get("title") or "").lower() == dead_name:
                    continue
                k += 1
                if k == 1:
                    sizes[r.get("guid") or i] = int(r.get("size") or 0)
            n = k if n is None else min(n, k)
        item["release_size"] = sum(sizes.values()) if all(sizes.values()) else 0
        return n or 0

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
    ``l_missing(row)``: nothing is at L on any disk. ``l_foreign(row)``: L is there (one disk path) and is
    another file, not a link to this row's id. ``busy(id)``: a promote, demote or restore of the row is
    running. ``watching(id)``: someone is watching it. ``healthy()``: AltMount answers.
    ``confirm(db, row)``: "gone", "readable" or "unsure" (lostcheck.confirm); None means never delete.
    ``restore_start(db, row)``: "started", "busy" or "unavailable"; the restore runs in its own thread and
    reports back through ``restore_result``. ``has_restore(row)``: a restore path is on disk.
    ``relink_l(row)``: put the tierfs symlink back at a missing L. ``reattach(link)``: put back a
    detached L from the ``(path, target)`` recorded before the detach. ``l_link(row)``: that pair.
    ``alert(kind, id, **detail)``: the runner's alert.
    """

    def __init__(self, *, state, arrs, l_ok, busy, healthy, alert, kv_get, kv_set,
                 enabled=True, max_per_night=3, clock=time.time, detach_l=None, id_lock=None,
                 confirm=None, confirm_delay_s=CONFIRM_DELAY, restore_start=None, has_restore=None,
                 watching=None, l_missing=None, relink_l=None, reattach=None, l_link=None, l_foreign=None, room=None,
                 unroom=None):
        self.state, self.arrs = state, arrs
        # detach_l(row) -> restore() or None: remove L (the tierfs symlink) so the arr has no file to
        # move to its recycle bin; restore() puts it back. None: not available.
        self.detach_l = detach_l
        # id_lock(db, id): context manager yielding True when the row's id lock (ops._id_lock) is held.
        # None: no lock (tests, a runner without ops).
        self.id_lock = id_lock
        self.l_ok, self.busy, self.healthy, self.alert = l_ok, busy, healthy, alert
        self.kv_get, self.kv_set = kv_get, kv_set
        self.enabled, self.max_per_night, self.clock = enabled, max(1, int(max_per_night)), clock
        self.confirm, self.confirm_delay_s = confirm, float(confirm_delay_s)
        self.restore_start = restore_start
        self.has_restore = has_restore or (lambda row: bool(row.get("nzb_path2")))
        self.watching = watching or (lambda id: False)
        self.l_missing = l_missing or (lambda row: False)
        self.l_foreign = l_foreign or (lambda row: False)
        self.relink_l, self.reattach, self.l_link = relink_l, reattach, l_link
        # does a new copy of n bytes fit in the day's limit (None: in no day's)? take books it; unroom(db, n, since) gives it back
        self.room = room or (lambda db, n, take: True)
        self.unroom = unroom or (lambda db, n, since: None)
        # ``_work``: the weekly thread (process) and the runner's lost pass (retry_pending) both reach
        # run_pending; one at a time, so a row is acted on once. It is held across the slow confirm.
        # ``_lock``: only a read-modify-write of kv, never held across a network call or the confirm:
        # the runner's main pass (mark_lost) and the restore thread (restore_result) take this one.
        self._work = threading.RLock()
        self._lock = threading.RLock()

    # ---- kv helpers

    def pending(self, db) -> dict:
        return dict(self.kv_get(db, "lost_pending", {}) or {})

    def _save_pending(self, db, p):
        self.kv_set(db, "lost_pending", p)

    def _pend_set(self, db, id, **fields):
        """Change fields of one pending entry (what is stored now, not a list read earlier)."""
        with self._lock:
            p = self.pending(db)
            if id in p:
                p[id] = {**p[id], **fields}
                self._save_pending(db, p)

    def asked(self, db, id):
        """Somebody opened or played the lost file: for ASKED_TTL the day's limit for new copies does not hold it up."""
        if held(self.pending(db).get(id) or {}):
            self._backoff_clear(db, id)
        self._pend_set(db, id, asked=self.clock())

    def _book(self, db, id, ent, n, now, take=True) -> bool:
        """A replacement the arr fetches is a new copy like any other. True when it fits (`take` books it, `ent` says so) or
        somebody waits for it. Else `ent` says what it waits for (`waiting`); one over the whole day's limit gets its alert."""
        ent.pop("needs", None)
        ent.pop("too_big", None)
        if not n or still_asked(ent, now):
            return True
        fits = self.room(db, n, take)
        if fits:
            if take:
                ent["booked"] = [now, n]
            return True
        ent["too_big" if fits is None else "needs"] = n
        if fits is None:
            self._once(db, "lost_no_way_back", id, reason=f"its replacement ({n / 1e9:.0f} GB) is over the day's limit for new "
                       "copies; it is fetched when somebody opens it")
        return False

    def _unbook(self, db, ent) -> None:
        """Nothing was requested: the day gets the bytes back."""
        at, n = ent.pop("booked", None) or (0, 0)
        if n:
            self.unroom(db, n, at)

    def _no_room(self, db, id, ent, n, now, take=False):
        """None when `_book` finds room; else the row waits, which is no failed try, and nothing is asked until then."""
        if self._book(db, id, ent, n, now, take):
            return None
        self._pend_set(db, id, needs=ent.get("needs"), too_big=ent.get("too_big"))
        return self._defer(db, id, now, DAY if ent.get("too_big") else 3600.0,
                           f"no room for {n / 1e9:.1f} GB in the day's limit for new copies")

    def no_room_for_swap(self, db, id, n) -> None:
        """The swap of a lost row to its backup, `n` bytes, found no room: it waits as one the arr would fetch for."""
        self._no_room(db, id, {}, n, self.clock())

    def _tracked(self, db) -> dict:
        return dict(self.kv_get(db, "redownloads", {}) or {})

    def _restores(self, db) -> dict:
        return dict(self.kv_get(db, "lost_restore", {}) or {})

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
        """Note that a row is lost; it is confirmed and acted on later. Nothing changes in the row
        but its note. Returns True when the row was newly marked."""
        row = self.state.get(db, id)
        if row is None or row["state"] not in ("offloaded", "promoting", "failed") or not row.get("lib_path"):
            return False
        if row["state"] == "failed" and str(row.get("restore_note") or "").startswith("restored"):
            return False  # a restored row has its way back: not a lost row
        if str(row.get("restore_note") or "") in TERMINAL_NOTES:
            return False  # already answered for good
        p = self.pending(db)
        new = id not in p
        if new:
            p[id] = {"kind": kind, "since": self.clock()}
            self._save_pending(db, p)
            self.state.log_event(db, id, "lost_exact_file", {"how": kind, "why": why})
        # also a row a check listed before its promote failed: without the note the next pass drops it
        if row["state"] == "failed" and not is_lost_note(row.get("restore_note")):
            self.state.update_if(db, id, "failed",
                                 restore_note=f"{NOTE_PENDING}; {row.get('restore_note') or why}")
        return new

    def process(self, db, lost, info, now=None):
        with self._work:
            return self._process(db, lost, info, now)

    def _process(self, db, lost, info, now=None):
        """Called once by the nightly check: ``lost`` are the rows it just confirmed (b),
        ``info`` says whether a provider could not be asked. Does the tracking, then the
        non-destructive work (confirming, restoring) and, when every guard passes, the acting."""
        now = self.clock() if now is None else now
        with self._lock:
            p = self.pending(db)
            new = []
            for lr in lost:
                row = self.state.get(db, lr["id"])
                if (row is not None and lr["id"] not in p and row.get("lib_path")
                        and str(row.get("restore_note") or "") not in TERMINAL_NOTES):
                    p[lr["id"]] = {"kind": "b", "since": now}
                    new.append(lr["id"])
            if p != self.pending(db):
                self._save_pending(db, p)
            # the same record mark_lost writes: a row is marked lost once, by whichever of the
            # nightly check and a failed promote sees it first
            for id in new:
                self.state.log_event(db, id, "lost_exact_file",
                                     {"how": "b", "why": "the nightly check found it unreadable"})
        if not self.enabled:
            for id in p:
                self._once(db, "lost_file", id, reason="auto re-download is off")
            return
        if info.get("provider_trouble"):
            self.kv_set(db, "redownload_trouble_day", self._day(now))
        self._resume(db, now)
        try:
            self.track(db, now)
        except Exception as e:  # noqa: BLE001
            log.error("redownload tracking failed: %s", type(e).__name__)
        why = self._guard(info)
        if why:
            if p:
                log.warning("redownload: %d lost row(s) wait: %s", len(p), why)
        else:
            self.kv_set(db, "redownload_guard_day", self._day(now))
        self.run_pending(db, now, destructive=not why)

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
        with self._work:
            return self._retry_pending(db, now)

    def _retry_pending(self, db, now=None):
        """Each runner pass: finish what a crash left, then go on with the pending rows. Confirming
        and restoring need no night; a delete does: only on a day whose nightly check passed the
        guards (with that day's provider trouble, if any, remembered), and the guards are asked again."""
        now = self.clock() if now is None else now
        if not self.enabled:
            return
        self._resume(db, now)
        if not self.pending(db):
            return
        day = self._day(now)
        trouble = self.kv_get(db, "redownload_trouble_day") == day
        why = self._guard({"provider_trouble": trouble})
        night = self.kv_get(db, "redownload_guard_day") == day
        if why:
            log.warning("redownload: pending rows wait: %s", why)
        self.run_pending(db, now, destructive=night and not why)

    def reset(self, db):
        """Forget the pending list and tonight's mass-loss mark (the --reset-redownload flag). Rows are not
        touched: a row still lost is marked again by the next nightly check. Returns how many were pending."""
        with self._work, self._lock:
            n = len(self.pending(db))
            self._save_pending(db, {})
            self.kv_set(db, "redownload_night", {})
            self.kv_set(db, "redownload_backoff", {})
            return n

    def restore_result(self, db, id, ok, reason="", now=None):
        """The runner's restore thread reports how a restore of a lost row ended."""
        with self._lock:
            now = self.clock() if now is None else now
            r = self._restores(db)
            n = int((r.get(id) or {}).get("n") or 0) + (0 if ok else 1)
            hard = (not ok) and (n >= 3 or "missing" in str(reason))
            r[id] = {"state": "done" if ok else "failed", "ts": now, "n": n, "hard": hard,
                     "reason": str(reason)[:200], "next": now + 3600.0}
            self.kv_set(db, "lost_restore", r)
            self.state.log_event(db, id, "lost_restore_done" if ok else "lost_restore_failed",
                                 {"reason": str(reason)[:200], "hard": hard})

    # ---- a crash between the intent and the delete

    def _resume(self, db, now):
        """An entry written before an arr delete whose outcome was never noted: ask the arr. File
        record gone: the delete happened, go on to the search. Still there: the delete did not happen,
        roll back (put a detached L back), nothing was changed in the row. An arr that cannot answer
        leaves it for the next pass."""
        if self.arrs is None:
            return
        tracked = self._tracked(db)
        for id, ent in list(tracked.items()):
            if (ent.get("deleted") is True and not ent.get("searches") and ent.get("last_search") is None
                    and now - float(ent.get("requested_ts") or 0) >= 30.0
                    and self.state.get(db, id) is not None):
                if ent.get("announced"):
                    self._search_again(db, id, ent, now)  # the arr took the delete; only the search failed
                else:
                    self._requested(db, id, ent, now)  # a run ended between the delete and the search
                continue
            if ent.get("deleted") is not False:
                continue
            try:
                gone = self.arrs.file_gone(ent)
            except ArrError:
                continue
            except Exception:  # noqa: BLE001
                continue
            row = self.state.get(db, id)
            if gone and row is not None:
                log.warning("redownload %s: resuming a request whose delete already happened", id)
                self._requested(db, id, ent, now)
                continue
            if not gone:
                self._rollback(db, id, ent, "the delete did not happen")
            else:
                tracked.pop(id, None)
                self.kv_set(db, "redownloads", {k: v for k, v in self._tracked(db).items() if k != id})

    def _search_again(self, db, id, ent, now):
        """The arr's file record is gone and its search did not go through (the arr was restarting): try
        the search alone, with a back-off, and say nothing more (the request was announced once)."""
        if now < float(ent.get("search_next") or 0):
            return
        done = self._search_step(db, id, ent, now)
        if done:
            ent.pop("search_next", None)
            ent.pop("search_fails", None)
        elif done is None:  # no room in the day's limit: no failed try
            ent["search_next"] = now + 3600.0
        else:
            n = int(ent.get("search_fails") or 0) + 1
            ent["search_fails"] = n
            ent["search_next"] = now + min(BACKOFF_BASE * 2 ** (n - 1), BACKOFF_CAP)
        tracked = self._tracked(db)
        tracked[id] = ent
        self.kv_set(db, "redownloads", tracked)

    def _rollback(self, db, id, ent, why):
        self._unbook(db, ent)
        link = ent.get("l_link")
        if link and self.reattach is not None:
            try:
                self.reattach(link)
            except OSError as e:
                log.error("redownload %s: could not put L back: %s", id, e)
        tracked = self._tracked(db)
        tracked.pop(id, None)
        self.kv_set(db, "redownloads", tracked)
        self.state.log_event(db, id, "redownload_rolled_back", {"reason": why})

    # ---- acting

    def _valid(self, row) -> bool:
        """The row is still one the lost flow acts on. Not one whose path register released (a file the
        arr imported is at L now: ``lib_path`` None, ``NOTE_DONE``), nor one already answered for good."""
        if row is None or not row.get("lib_path"):
            return False
        if str(row.get("restore_note") or "") in TERMINAL_NOTES:
            return False
        if row["state"] in ("offloaded", "promoting"):
            return True
        return row["state"] == "failed" and is_lost_note(row.get("restore_note"))

    def _save_unacted(self, db, acted):
        """Save the stored list minus the rows this pass already acted on or dropped. Built from what is stored
        now, not from the list read at the start: a row marked meanwhile stays, an acted one never comes back."""
        with self._lock:
            self._save_pending(db, {k: v for k, v in self.pending(db).items() if k not in acted})

    def run_pending(self, db, now, destructive=True):
        with self._work:
            return self._run_pending(db, now, destructive)

    def _can_restore(self, db, row) -> bool:
        """A restore path exists, can be started, and has not failed for good."""
        if self.restore_start is None or not self.has_restore(row):
            return False
        return not (self._restores(db).get(row["id"]) or {}).get("hard")

    def _restore_first(self, db, row, now) -> bool:
        """The restore path is the way back to take now: it can be restored and no failed try of it
        is waiting out its back-off. A row whose restore just failed goes on to the arr meanwhile (a
        confirmed loss is not left missing for the back-off); the restore is tried again after it,
        when the row is still pending."""
        if not self._can_restore(db, row):
            return False
        rs = self._restores(db).get(row["id"]) or {}
        return not (rs.get("state") == "failed" and now < float(rs.get("next") or 0))

    def _run_pending(self, db, now, destructive=True):
        with self._lock:  # mark_lost writes the note that makes a failed row valid: before this look or after it
            p = {id: v for id, v in self.pending(db).items() if self._valid(self.state.get(db, id))}
            self._save_pending(db, p)
        if not p:
            return
        day = self._day(now)
        night = self.kv_get(db, "redownload_night", {}) or {}
        if night.get("day") != day:
            night = {"day": day, "n": 0}
        lost = sum(not held(e) for e in p.values())  # those that wait for room were looked at on a night within the limit
        mass = lost > self.max_per_night  # also those a backup could be swapped in for: a bad night starts nothing
        if mass:
            if destructive and night.get("mass") != day:
                night["mass"] = day
                self.kv_set(db, "redownload_night", night)
                self.alert("mass_loss", "-", lost=lost, limit=self.max_per_night)
                for id in sorted(p):
                    self.state.log_event(db, id, "mass_loss", {"lost": lost})
            if destructive:
                log.error("redownload: %d rows lost (limit %d a night); replacing none. To act on them, set "
                          "TIERING_REDOWNLOAD_MAX_PER_NIGHT to at least %d and restart; to forget the list "
                          "(the next nightly check marks again what is still lost) run the runner once with "
                          "--reset-redownload", lost, self.max_per_night, lost)
        for id in sorted(p):
            may_delete = destructive and not mass and night["n"] < self.max_per_night
            res = self._act(db, id, now, may_delete, not mass)
            if res == "requested":
                night["n"] += 1
            if res in ("requested", "dropped"):
                self._save_unacted(db, {id})  # this one only: a row marked again meanwhile stays
            self.kv_set(db, "redownload_night", night)

    def _defer(self, db, id, now, secs, why):
        b = self._backoff(db)
        b[id] = {"n": int((b.get(id) or {}).get("n") or 0), "next": now + secs}
        self.kv_set(db, "redownload_backoff", b)
        log.info("redownload %s: %s", id, why)
        return "wait"

    @staticmethod
    def _has_identity(row) -> bool:
        if row.get("kind") == "movie":
            return bool(row.get("imdb_id"))
        return bool(row.get("kind") == "episode" and row.get("tvdb_id") and row.get("season") is not None
                    and row.get("episode") is not None)

    def _let_go(self, db, id, row, now, note, event, why) -> str:
        """Nothing is left to do for this row that is safe: it leaves the pending list with a terminal
        note (so the runner does not mark it again) and one alert. Nothing is deleted or restored."""
        self._backoff_clear(db, id)
        self.state.log_event(db, id, event, {"reason": why})
        if row["state"] == "failed":
            self.state.update_if(db, id, "failed", restore_note=note)
        else:
            self.state.update_if(db, id, row["state"], state="failed", restore_note=note)
        self._once(db, "lost_no_way_back", id, reason=why)
        log.warning("redownload %s: %s", id, why)
        return "dropped"

    def _act(self, db, id, now, may_delete=True, may_restore=True) -> str:
        """requested, dropped (nothing to do for this row any more) or wait."""
        row = self.state.get(db, id)
        if not self._valid(row):
            return "dropped"
        if self.busy(id) or self.watching(id):
            return "wait"  # a promote or restore runs, or someone is watching: nothing is changed
        if now < float((self._backoff(db).get(id) or {}).get("next") or 0):
            return "wait"  # an arr error or an unclear answer: not again before its back-off ends
        if self.confirm is None:
            return self._defer(db, id, now, 600.0, "no independent check is wired; nothing is done")
        if not self.l_ok(row) and self.l_foreign(row):
            return self._l_not_ours(db, id, row)  # another file is at L: nothing to confirm, restore or delete
        ent = self.pending(db).get(id) or {}
        can_restore = may_restore and self._restore_first(db, row, now)
        if not can_restore:  # a way back that asks the arr for nothing needs no room
            out = self._no_room(db, id, dict(ent), ent.get("needs"), now)
            if out is not None:
                return out
        day = self._day(now)
        # confirming is a full STAT of the NZB on every provider: no more than the guards need.
        # While the second look is not due, while a restore of the row runs, and (a row that can only
        # be deleted, which a row whose restore failed is until the restore's back-off ends) on a day
        # without a night to delete on, it is not asked more than once.
        first = ent.get("gone_since")
        if first is not None and now < float(first) + self.confirm_delay_s:
            return self._defer(db, id, now, float(first) + self.confirm_delay_s - now,
                               "the second look at the lost copy is not due")
        if can_restore:
            out = self._restore_wait(db, id, now)
            if out is not None:
                return out
        if not may_delete and not can_restore:
            if ent.get("checked_day") == day:
                return "wait"  # looked today, and nothing can be deleted now: not asked again today
            self._pend_set(db, id, checked_day=day)
        # 1. independent confirmation: one failed promote proves nothing
        try:
            verdict = self.confirm(db, row)
        except Exception as e:  # noqa: BLE001
            log.error("redownload %s: confirming failed: %s", id, type(e).__name__)
            verdict = "unsure"
        if verdict == "readable":
            # a row that reads right but cannot be recovered yet stays on the list: an older "gone"
            # no longer counts as the first of the two looks
            self._pend_set(db, id, gone_since=None)
            return self._recover(db, id, row, now)
        if verdict != "gone":
            # asked again 10 min later, doubling to a day: an answer that stays unclear (a provider that
            # keeps failing, an NZB on disk that does not parse) is not a full STAT every pass
            return self._held_off(db, id, now, "the lost copy could not be confirmed either way")
        ent = self.pending(db).get(id) or {}
        first = ent.get("gone_since")
        if first is None:
            self._pend_set(db, id, gone_since=now)
            self.state.log_event(db, id, "lost_unconfirmed", {"again_after_s": self.confirm_delay_s})
            if self.confirm_delay_s > 0:
                return self._defer(db, id, now, self.confirm_delay_s, "the lost copy is looked at again later")
            first = now
        if now - float(first) < self.confirm_delay_s:
            return "wait"
        l_here = self.l_ok(row)
        l_gone = (not l_here) and self.l_missing(row)
        if not (l_here or l_gone):
            # nothing is restored over L or deleted when it is not this row's link (the restore itself
            # would refuse, try after try)
            return self._l_not_ours(db, id, row)
        item = None
        if l_gone:
            out, item = self._ask_arr_l_gone(db, id, row, now)
            if out is not None:
                return out
        # 2. a way back that deletes nothing: the restore path
        if can_restore:
            out = self._restore_route(db, id, row, now)
            if out is not None:
                return out
        if not may_delete:
            return "wait"
        # 3. the arr file and L go only for a replacement the arr offers
        try:
            if not l_gone:
                item = self.arrs.find(row.get("lib_path") or "")
        except ArrError as e:
            return self._arr_failed(db, id, f"arr lookup: {e}", now)
        if item is None:
            n = int((self.pending(db).get(id) or {}).get("no_item") or 0) + 1
            self._pend_set(db, id, no_item=n)
            delay = min(BACKOFF_BASE * 2 ** (n - 1), BACKOFF_CAP)
            self.state.log_event(db, id, "redownload_skipped",
                                 {"reason": "no arr item has it", "try": n, "retry_in_s": delay})
            if n >= NO_ITEM_TRIES:
                return self._let_go(db, id, row, now, NOTE_NO_ITEM, "redownload_no_item",
                                    "no arr item holds this file; given up after %d tries" % n)
            self._once(db, "redownload_failed", id, reason="no arr item holds this file")
            return self._defer(db, id, now, delay, "no arr item holds this file")
        bad = self.arrs.identity_mismatch(item, row)
        if bad:  # the path matched but the arr's title is not (provably) the row's: delete nothing
            n, delay = self._bump(db, id, now)  # the same back-off as an arr error: one event a window
            self.state.log_event(db, id, "redownload_skipped",
                                 {"reason": f"arr item mismatch: {bad}", "try": n, "retry_in_s": delay})
            self._once(db, "redownload_failed", id, reason=f"arr item mismatch: {bad}")
            log.error("redownload %s: the arr item at this path is not provably this title (%s); nothing "
                      "deleted", id, bad)
            return "wait"
        try:
            found = self.arrs.releases(item, row)
        except ArrError as e:
            return self._arr_failed(db, id, f"arr release lookup: {e}", now)
        if found < 1:
            self._pend_set(db, id, needs=None, too_big=None)  # nothing to keep room for
            self._once(db, "lost_no_way_back", id,
                       reason="no restore path and no acceptable replacement release; nothing deleted")
            return self._wait_not_delete(db, id, now,
                                         "the arr offers no acceptable replacement; nothing deleted")
        if self.id_lock is None:
            return self._delete_and_request(db, id, item, now)
        with self.id_lock(db, id) as held:
            if not held:  # a promote or restore holds the row: not confirmed again for 10 min
                return self._defer(db, id, now, 600.0, "a promote or restore holds the row")
            return self._delete_and_request(db, id, item, now)

    def _ask_arr_l_gone(self, db, id, row, now):
        """L is gone: before anything is put back there (a restore, a relink of a copy that reads right),
        ask the arr what it holds for the title. A file under another name is an upgrade the arr imported,
        no item is a title deleted in the arr: either way the old release is not put back and the row is let
        go. Returns (result, item): a result to return, or None and the arr item (None when the row has no
        identity to ask by)."""
        if self.arrs is None:
            return self._held_off(db, id, now, "L is missing and no arr can be asked"), None
        try:
            item = self.arrs.find(row.get("lib_path") or "")
            if item is None:
                item = self.arrs.by_identity(row)
                if item is not None and item.get("file_id") is not None:
                    return self._let_go(db, id, row, now, NOTE_REPLACED, "redownload_skipped",
                                        "L is missing and the arr already has a file for it"), None
                if item is None and self._has_identity(row):
                    return self._let_go(db, id, row, now, NOTE_NO_ITEM, "redownload_skipped",
                                        "L is missing and the arr has no item for the title"), None
        except ArrError as e:
            return self._arr_failed(db, id, f"arr lookup: {e}", now), None
        return None, item

    def _l_not_ours(self, db, id, row) -> str:
        """L is neither this row's tierfs symlink nor missing. Nothing is restored over it or deleted. A
        file of another at L (the arr imported one, a user put one there) ends the row's lost flow: a
        failed row gets ``NOTE_L_OTHER`` (it is not marked lost again), an offloaded one is left to the
        runner's reconcile (``L replaced``). One that cannot be told (no disk has its folder, several have
        L) leaves the list with one event; a later check marks it again if it is still lost."""
        self._backoff_clear(db, id)
        if self.l_foreign(row):
            self.state.log_event(db, id, "redownload_skipped", {"reason": "another file is at L"})
            if row["state"] == "failed":
                self.state.update_if(db, id, "failed", restore_note=NOTE_L_OTHER)
            log.warning("redownload %s: another file is at L; the row's lost flow ends, nothing done", id)
            return "dropped"
        self.state.log_event(db, id, "redownload_skipped",
                             {"reason": "L is not the tierfs symlink for this row"})
        log.warning("redownload %s: L is not the tierfs symlink for this row; nothing done", id)
        return "dropped"

    def _recover(self, db, id, row, now) -> str:
        """The exact copy reads right: the row goes back to offloaded. A missing L is put back only after
        the arr is asked (an upgrade or a deleted title is never brought back); the change is made under
        the row's id lock (a restore or promote holding it means wait)."""
        if not self.l_ok(row):
            if self.l_missing(row):
                out, _item = self._ask_arr_l_gone(db, id, row, now)
                if out is not None:
                    return out
            elif self.l_foreign(row):
                return self._l_not_ours(db, id, row)
            else:
                return self._recover_blocked(db, id, now)
        if self.id_lock is None:
            return self._recover_locked(db, id, row, now)
        with self.id_lock(db, id) as held:
            if not held:  # a promote or restore holds the row: not confirmed again for 10 min
                return self._defer(db, id, now, 600.0, "a promote or restore holds the row")
            return self._recover_locked(db, id, row, now)

    def _held_off(self, db, id, now, why) -> str:
        """Wait without acting, and not confirm again before the back-off ends (10 min, doubling to a
        day): each confirm is a full STAT."""
        n, delay = self._bump(db, id, now)
        log.info("redownload %s: %s (try %d, next in %d min)", id, why, n, delay // 60)
        return "wait"

    def _recover_locked(self, db, id, row, now) -> str:
        cur = self.state.get(db, id)
        if not self._valid(cur):
            return "dropped"  # the lost flow no longer acts on it (restored, taken back by register)
        if cur["state"] != row["state"]:
            return self._held_off(db, id, now, "the row changed while it was confirmed")
        if not self.l_ok(cur):
            if not (self.l_missing(cur) and self.relink_l is not None and self.relink_l(cur)):
                return self._recover_blocked(db, id, now)
        if not self.state.update_if(db, id, cur["state"], state="offloaded", restore_note=None):
            return self._held_off(db, id, now, "the row changed while it was confirmed")
        self._backoff_clear(db, id)
        self.state.log_event(db, id, "lost_recovered", {"was": cur["state"]})
        self.alert("lost_recovered", id)
        return "dropped"

    def _recover_blocked(self, db, id, now) -> str:
        """The copy reads right but L cannot be put back (nor told apart): one alert, and the row is
        looked at again 10 min later, doubling to a day (each look is a full STAT)."""
        self._once(db, "lost_recover_blocked", id, reason="the copy reads right but L cannot be put back")
        return self._held_off(db, id, now, "recovered copy, but L cannot be put back")

    def _restore_wait(self, db, id, now):
        """Before the confirm: a restore of the row that ended well ("dropped"), runs or waits out its
        back-off ("wait"); None when the restore route may be taken (again). `_act` asks it only for a
        row `_restore_first` keeps on the restore: one whose try failed lately goes to the arr instead."""
        rs = self._restores(db).get(id) or {}
        state = rs.get("state")
        if state == "done":
            return "dropped"
        if state == "started" and now - float(rs.get("ts") or 0) < RESTORE_STALE:
            return "wait"
        if state == "failed" and now < float(rs.get("next") or 0):
            return "wait"
        return None

    def _restore_route(self, db, id, row, now):
        """Hand the row to the restore (it changes nothing until the copy is verified). "wait",
        "dropped", or None when the restore path is dead and the arr has to be asked."""
        rs = self._restores(db).get(id) or {}
        out = self._restore_wait(db, id, now)
        if out is not None:
            return out
        try:
            res = self.restore_start(db, row)
        except Exception as e:  # noqa: BLE001
            log.error("redownload %s: restore did not start: %s", id, type(e).__name__)
            res = "unavailable"
        if res == "started":
            with self._lock:
                r = self._restores(db)
                r[id] = {**rs, "state": "started", "ts": now}
                self.kv_set(db, "lost_restore", r)
            self.state.log_event(db, id, "lost_restore_started", {})
            return "wait"
        if res == "busy":
            return "wait"
        return None

    def _wait_not_delete(self, db, id, now, reason) -> str:
        n, delay = self._bump(db, id, now)
        self.state.log_event(db, id, "redownload_skipped", {"reason": reason, "try": n, "retry_in_s": delay})
        self._once(db, "redownload_failed", id, reason=reason)
        log.warning("redownload %s: %s", id, reason)
        return "wait"

    def _delete_and_request(self, db, id, item, now) -> str:
        """With the id lock held (when there is one): the last checks, the intent, the delete, the search."""
        # right before the delete: the row, L again, and nobody watching
        row = self.state.get(db, id)
        l_ok = self.l_ok(row) if row else False
        if (not self._valid(row) or not (l_ok or self.l_missing(row)) or self.watching(id)
                or self.busy(id)):
            self.state.log_event(db, id, "redownload_skipped",
                                 {"reason": "L or the row changed during the lookup"})
            return "wait"
        ent = {**item, "searches": 0, "last_search": None, "requested_ts": now, "stalled": False, "deleted": False,
               "asked": (self.pending(db).get(id) or {}).get("asked"),
               "bytes": item.get("release_size") or int(row.get("size") or 0)}
        out = self._no_room(db, id, ent, ent["bytes"], now, take=True)
        if out is not None:
            return out
        if item.get("file_id") is None:
            # the arr has no file record for it (L was already gone): there is nothing to delete
            return self._requested(db, id, {**ent, "deleted": True}, now)
        # the intent is written BEFORE the delete: a run that ends right after it still gets its search
        # (or, when the delete did not happen, is rolled back by the next pass)
        tracked = self._tracked(db)
        tracked[id] = ent
        self.kv_set(db, "redownloads", tracked)
        try:
            self._delete_file(db, id, row, item, ent)
        except ArrError as e:
            # the file record already gone (a 404, or a 500 for a record the arr no longer has) is what
            # the delete wanted: go on to the search
            try:
                gone = "status 404" in str(e) or self.arrs.file_gone(item)
            except ArrError:
                gone = False
            if not gone:
                self._rollback(db, id, ent, f"arr delete failed: {e}")
                return self._arr_failed(db, id, f"arr delete: {e}", now)
            self.state.log_event(db, id, "redownload_file_already_gone", {"reason": str(e)})
            # the arr's delete would have removed L; here nothing did, and a dead symlink at the path would make
            # the import land beside it or fail on the name
            if self.detach_l is not None and l_ok:
                try:
                    self.detach_l(row)
                except OSError as oe:
                    log.error("redownload %s: could not detach L: %s", id, oe)
        return self._requested(db, id, ent, now)

    def _requested(self, db, id, ent, now) -> str:
        """The arr's file record is gone: note it, search, alert."""
        self._backoff_clear(db, id)
        self._save_unacted(db, {id})
        ent["deleted"] = True
        tracked = self._tracked(db)
        tracked[id] = ent
        self.kv_set(db, "redownloads", tracked)
        self.state.log_event(db, id, "redownload_requested",
                             {"title": ent.get("title"), "kind": ent["kind"]})
        row = self.state.get(db, id)
        if row is not None:
            if row["state"] != "failed":
                self.state.update_if(db, id, row["state"], state="failed", restore_note=NOTE_REQUESTED)
            else:
                self.state.update_if(db, id, "failed", restore_note=NOTE_REQUESTED)
        self._search_step(db, id, ent, now)
        tracked = self._tracked(db)
        tracked[id] = ent
        self.kv_set(db, "redownloads", tracked)
        self.alert("redownload_requested", id, title=ent.get("title"), arr=ent["kind"])
        ent["announced"] = True  # the event, the note and the alert are done: a later pass only searches
        tracked = self._tracked(db)
        tracked[id] = ent
        self.kv_set(db, "redownloads", tracked)
        return "requested"

    def _delete_file(self, db, id, row, item, ent) -> None:
        """Delete the arr's file record. An arr with a recycle bin tries to move the file and answers
        500 when it cannot (the bin is on another or a read-only filesystem, and L is a symlink into
        the tierfs mount). Then L is detached (the arr has no file left to recycle) and the delete is
        tried once more; if it fails again, L is put back. The link is written down before the detach."""
        try:
            self.arrs.delete_file(item)
            return
        except ArrError as first:
            if self.detach_l is None or "status 500" not in str(first):
                raise
            link = self.l_link(row) if self.l_link is not None else None
            if link:
                ent["l_link"] = list(link)
                tracked = self._tracked(db)
                tracked[id] = ent
                self.kv_set(db, "redownloads", tracked)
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

    def _search_step(self, db, id, ent, now) -> bool | None:
        """Monitor the item if it is not, then search. Updates ent. True when searched, None when the day has no room for what
        it would download. Each search has one booking: the request's own, or a new one when that is a day old or given back."""
        if now - float((ent.get("booked") or [0])[0]) >= DAY and not self._book(db, id, ent, ent.get("bytes") or 0, now):
            log.info("redownload %s: no room in the day's limit for new copies; the search waits", id)
            return None
        try:
            changed = self.arrs.ensure_monitored(ent)
            if changed:
                self.state.log_event(db, id, "redownload_monitored", {"ids": len(changed)})
            self.arrs.search(ent)
        except ArrError as e:
            self._unbook(db, ent)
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
            if ent.get("deleted") is False:
                continue  # written before a delete that has not been confirmed: _act finishes it
            try:
                has = self.arrs.has_file(ent) if self.arrs is not None else False
            except ArrError as e:
                if "status 404" in str(e) and not ent.get("stalled"):
                    # the arr has the item itself no more: no search can bring a file. Said once,
                    # and "stalled" lets the runner's lost pass take the row up again
                    ent["stalled"] = True
                    self.state.log_event(db, id, "redownload_stalled", {"reason": "arr item gone"})
                    self.alert("redownload_stalled", id, title=ent.get("title"), reason="arr item gone")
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
