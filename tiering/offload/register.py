"""Create and refresh ``whole`` rows from Radarr and Sonarr.

Run once a night before the demote window (the runner calls ``register``).

For every movie file and episode file the arrs list, it upserts a row keyed on
``lib_path``, which is the share path ("Path namespaces" in OFFLOAD_DESIGN.md): the arr's
path mapped through TIERING_ARR_PATH_MAP, never a disk path. Size and mtime come from
the one existing disk candidate of that share path (``resolve``). No candidate counts as
``on_pool`` when the file is on a pool (cache) instead, waiting for the mover (it is
registered the night after the mover puts it on the array), else as ``missing_local``;
several count as ``ambiguous``. The file is skipped and counted, never guessed. The result carries ``listed`` (distinct share paths the arrs listed) next to
those counts so the caller can see trouble. An arr path that is under a
``TIERING_PATH_MAP`` disk prefix is rewritten to its share path with the reverse of the
map (``/mnt/disk1/movies/m.mkv`` becomes ``/mnt/user/movies/m.mkv``) and counted as
``disk_path_mapped``; a disk path no entry covers (an unraid disk or cache mount, or a
share equal to its disk) is skipped and counted as ``disk_path``. ``lib_path`` never holds
a disk path:

- a new row gets a fresh random 16-hex ``id``, ``state=whole``, ``size``,
  ``mtime_ns`` and the media identity (``title``, ``year``, ``imdb_id``,
  ``tvdb_id``, ``season``, ``episode``, ``release_name``) and ``play_ms``, the play
  time the arr measured from the file. ``sha256`` stays empty until qualify fills it;
- an existing row is only touched while ``state=whole``. Its identity fields are
  refreshed; when the size or mtime differs it takes the new ones and clears
  ``sha256``, ``head_b3``, ``tail_b3``, ``head_len``, ``tail_len``, ``nzb_path``
  and ``remote_path``, so qualify finds the NZB of the file that is there now. The write is
  ``update_if(db, id, "whole", ...)``, so a row the runner moved on is left alone;
- a path that is a symlink into the tierfs mount (`<id><ext>`) of a row that lists another path
  is that row's file after an arr rename: the row's ``lib_path`` is changed to the new path
  (counted as ``renamed``) so it can still be promoted, and no new row is made. It is refused
  (``renamed_skipped``) when the row is not ``offloaded`` or ``failed``, or the old path still
  holds a link to the same entry;
- it never deletes a row. A path the arrs no longer list is logged (only when
  both Radarr and Sonarr are configured and every arr answered: a missing answer
  is not a missing file);
- ``apply=False`` writes nothing and only reports what it would do.

Environment (nothing here is ever logged, including keys and URLs):
  RADARR_URL, RADARR_API_KEY
  SONARR_URL, SONARR_API_KEY   a comma list for more than one Sonarr; one key may
                               be given to be used for all of them
  TIERING_ARR_PATH_MAP         ``arr_prefix=share_prefix`` pairs, comma separated, the
                               longest matching prefix wins. Optional: unset means the
                               arrs report the share path (the one Plex reports)
  TIERING_PATH_MAP             ``share_prefix=disk_prefix``, one entry per disk (see
                               paths.py). Used only to find the file to stat; it never
                               changes the path that is stored. Unset: the share path
                               itself is stat'ed
  TIERING_ARR_ALLOW_HTTP=1     allow plain http to an arr that is not on localhost
                               (a trusted LAN only; the key is sent in a header)

The API key is sent in the ``X-Api-Key`` header, never in a URL. mtime comes from
the local file: the arrs do not report it.

State functions used: ``by_path``, ``upsert``, ``update_if``, ``list_files``,
``log_event``.
"""
from __future__ import annotations

import datetime
import hashlib
import http.client
import json
import logging
import os
import re
import secrets
import sqlite3
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from . import paths

log = logging.getLogger(__name__)

_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
_LIMIT = 256 * 1024 * 1024
STALE = ("sha256", "head_b3", "tail_b3", "head_len", "tail_len", "nzb_path", "nzb_path2",
         "twin_nzb_path", "twin_remote_path", "restore_score", "restore_note", "remote_path")
IDENTITY = ("title", "year", "imdb_id", "tvdb_id", "season", "episode", "release_name", "kind")
# what the arr says now about which title and episode a file is: kept current on every row,
# whatever its state (a TVDB renumber moves an offloaded file's season and episode too)
ARR_IDENTITY = ("tvdb_id", "season", "episode", "arr_file_id", "alt_titles", "series_type",
                "air_date", "absolute", "major")  # numbering and names; the title itself is never rewritten
_BATCH_KEY = re.compile(r"r\d+-m\d+\Z")  # born_batch's NZB file name, once stored as the release name
REFRESHED = IDENTITY + ("play_ms", "arr_file_id", "alt_titles", "series_type", "air_date",
                        "absolute", "major")  # refreshed on a whole row when the arr has a value


class ArrError(Exception):
    pass


def _escalate(status=None, raw=None):
    """Tell the escalation reporter (off unless configured, see escalate.py): a 401/403 or 429
    from an arr needs a person (no fix task), an answer that is not JSON is a code-fixable schema fault
    unless it is a login page (auth, a person).
    Timeouts, 5xx and outages are never reported. Never raises."""
    try:
        from . import escalate
        rep = escalate.shared("arr-api")
        if rep is None:
            return
        if raw is not None:
            rep.note_not_json(raw, fn="ArrClient._send")  # a login page is auth (a person), else a schema fault
        else:
            rep.note_status(status)
    except Exception:  # noqa: BLE001  # a failed report must never fail the arr call
        pass


_now = time.time  # injectable clock


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):  # the key header must not follow a redirect
        return None


class ArrClient:
    """Minimal Radarr/Sonarr v3 API client. The key is a header and is never logged."""

    def __init__(self, url: str, key: str, timeout: float = 60.0, allow_http: bool = False):
        u = urllib.parse.urlsplit(url.strip())
        if not u.hostname or u.scheme not in ("http", "https"):
            raise ArrError("bad arr url")
        if u.scheme == "http" and u.hostname not in _LOCAL_HOSTS and not allow_http:
            raise ArrError("plain http is only allowed to localhost")
        if not key:
            raise ArrError("missing api key")
        self._base = url.strip().rstrip("/")
        self._key = key
        self._timeout = timeout
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ctx), _NoRedirect())

    def __repr__(self) -> str:
        return "ArrClient()"

    def ident(self) -> str:
        """A stable name for this instance that survives a restart and a reordered URL list:
        a hash of its base URL (the URL itself is never stored or logged)."""
        return hashlib.sha256(self._base.lower().encode()).hexdigest()[:16]

    def post(self, path: str, body: dict):
        """POST a JSON body (the key goes in the header, as for a GET)."""
        req = urllib.request.Request(
            f"{self._base}{path}", data=json.dumps(body).encode(), method="POST",
            headers={"X-Api-Key": self._key, "Accept": "application/json",
                     "Content-Type": "application/json"})
        try:
            with self._opener.open(req, timeout=self._timeout) as r:
                raw = r.read(_LIMIT + 1)
        except urllib.error.HTTPError as e:
            _escalate(e.code)
            raise ArrError(f"arr status {e.code}") from None
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise ArrError(f"arr unreachable: {type(e).__name__}") from None
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            return {}

    def get(self, path: str, **params):
        return self._send("GET", path, params)

    def put(self, path: str, body):
        return self._send("PUT", path, None, body)

    def delete(self, path: str):
        return self._send("DELETE", path)

    def _send(self, method: str, path: str, params=None, body=None):
        """One request. Same rules for every verb: no redirects, the key only in a header
        (never logged), the answer size-limited. An empty answer (a delete) is None."""
        q = urllib.parse.urlencode(params or {})
        headers = {"X-Api-Key": self._key, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self._base}{path}" + (f"?{q}" if q else ""),
                                     data=data, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=self._timeout) as r:
                raw = r.read(_LIMIT + 1)
        except urllib.error.HTTPError as e:
            _escalate(e.code)
            raise ArrError(f"arr status {e.code}") from None
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise ArrError(f"arr unreachable: {type(e).__name__}") from None
        if len(raw) > _LIMIT:
            raise ArrError("response too large")
        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except ValueError:
            _escalate(raw=raw)
            raise ArrError("arr sent bad json") from None


def play_ms(f: dict):
    """The play time the arr measured from the file (``mediaInfo.runTime``, "h:mm:ss" or
    "mm:ss", seconds may have a fraction) in ms, or None when it has none."""
    mi = f.get("mediaInfo") if isinstance(f, dict) else None
    rt = mi.get("runTime") if isinstance(mi, dict) else None
    if not isinstance(rt, str):
        return None
    parts = rt.strip().split(":")
    if not 2 <= len(parts) <= 3:
        return None
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if any(n < 0 or n != n for n in nums):
        return None
    s = 0.0
    for n in nums:
        s = s * 60 + n
    return int(s * 1000) or None


def _whole_series(a) -> bool:
    """Is an alternate title the name of the whole series? Sonarr scopes a scene name to one
    season with ``seasonNumber`` / ``sceneSeasonNumber`` (unset or -1 is no season, as Sonarr
    reads them): such a name ("Title 2nd Season") numbers its episodes within that season, so
    it is never a name of the series as a whole."""
    if not isinstance(a, dict):
        return True
    for k in ("seasonNumber", "sceneSeasonNumber"):
        v = a.get(k)
        if v is not None and not (isinstance(v, int) and not isinstance(v, bool) and v == -1):
            return False
    return True


def _alt_titles(item) -> str | None:
    """The arr's alternate titles of a movie or series (scene and foreign names) that name the
    whole of it, as JSON. A title scoped to one season is left out (``_whole_series``)."""
    out = []
    for a in (item.get("alternateTitles") or []) if isinstance(item, dict) else []:
        t = a.get("title") if isinstance(a, dict) else a
        if isinstance(t, str) and t.strip() and t not in out and _whole_series(a):
            out.append(t)
    return json.dumps(out) if out else None


MAJOR_VOTES = 200_000  # provisional: IMDb votes from which a movie is worth a bigger file
_BIG_GENRES = {"Action", "Adventure", "Science Fiction", "Fantasy", "War", "Thriller"}


def _major(m) -> int | None:
    """1 when the movie has MAJOR_VOTES IMDb votes and is no documentary and no comedy (unless also a big
    genre), 0 when not, None when the arr gives no votes. The flag, not the votes: those change daily."""
    votes = ((m.get("ratings") or {}).get("imdb") or {}).get("votes")
    if not isinstance(votes, (int, float)):
        return None
    g = {x for x in m.get("genres") or () if isinstance(x, str)}
    return int(votes >= MAJOR_VOTES and "Documentary" not in g and ("Comedy" not in g or bool(g & _BIG_GENRES)))


def _import_ts(f) -> float | None:
    """When the arr imported this file (``dateAdded``, an ISO time), as epoch seconds. It is
    the arr's import history for the file: an upgrade or a re-import is a new file with a new
    date, while Plex keeps the old ratingKey and addedAt."""
    v = f.get("dateAdded") if isinstance(f, dict) else None
    if not isinstance(v, str) or not v:
        return None
    try:
        d = datetime.datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return d.timestamp()


def _movie_files(client: ArrClient):
    for m in client.get("/api/v3/movie"):
        f = m.get("movieFile") if isinstance(m, dict) else None
        if not f or not f.get("path"):
            continue
        yield {"path": f["path"], "size": f.get("size"), "scene": f.get("sceneName"),
               "play_ms": play_ms(f), "kind": "movie", "imported": _import_ts(f),
               "title": m.get("title"), "year": m.get("year") or None,
               "imdb_id": m.get("imdbId") or None, "tvdb_id": None,
               "season": None, "episode": None, "arr_file_id": f.get("id"),
               "alt_titles": _alt_titles(m), "major": _major(m)}


def _episode_files(client: ArrClient):
    for s in client.get("/api/v3/series"):
        sid = s.get("id")
        if sid is None:
            continue
        seen: dict = {}
        for ep in client.get("/api/v3/episode", seriesId=sid, includeEpisodeFile="true"):
            f = ep.get("episodeFile")
            if not f or not f.get("path"):
                continue
            key = (ep.get("seasonNumber"), ep.get("episodeNumber"))
            # a file that holds several episodes is listed once, under the first
            if f["path"] not in seen or key < seen[f["path"]][0]:
                seen[f["path"]] = (key, ep, f)
        for _, ep, f in seen.values():
            yield {"path": f["path"], "size": f.get("size"), "scene": f.get("sceneName"),
                   "play_ms": play_ms(f), "kind": "episode", "imported": _import_ts(f),
                   "title": s.get("title"), "year": s.get("year") or None,
                   "imdb_id": s.get("imdbId") or None, "tvdb_id": s.get("tvdbId") or None,
                   "season": ep.get("seasonNumber"), "episode": ep.get("episodeNumber"),
                   "arr_file_id": f.get("id"), "alt_titles": _alt_titles(s),
                   "series_type": s.get("seriesType") or None,
                   "air_date": ep.get("airDate") or None,
                   "absolute": ep.get("absoluteEpisodeNumber")}


def map_path(path: str, pairs: list[tuple[str, str]]) -> str:
    """Map an arr path to the share path; unchanged when no prefix matches."""
    for src, dst in pairs:
        if path == src or path.startswith(src + "/"):
            return dst + path[len(src):]
    return path


def default_resolver(env=None):
    """``resolve(share_path) -> [disk paths that exist]`` from TIERING_PATH_MAP.

    Unset: the share path itself, when it exists."""
    e = os.environ if env is None else env
    spec = (e.get("TIERING_PATH_MAP") or "").strip()
    if not spec:
        return lambda p: [os.path.normpath(p)] if os.path.lexists(p) else []
    pairs = paths.parse_path_map(spec)
    return lambda p: paths.disk_paths(p, pairs)


_NOT_POOLS = ("user", "user0", "disks", "remotes", "addons", "rootshare")


def pool_names(env=None, mnt: str = "/mnt") -> list[str]:
    """The pools (cache drives) to look on: TIERING_POOLS (a comma list of names) when set,
    else every ``/mnt/<x>`` directory that is not a disk, a user share mount, ``disks``,
    ``remotes``, ``addons`` or ``rootshare``."""
    e = os.environ if env is None else env
    spec = (e.get("TIERING_POOLS") or "").strip()
    if spec:
        return _split(spec)
    try:
        names = os.listdir(mnt)
    except OSError:
        return []
    return sorted(n for n in names if not n.startswith("disk") and n not in _NOT_POOLS
                  and os.path.isdir(os.path.join(mnt, n)))


def pool_paths(share_path: str, disk_map: list[tuple[str, str]], pools: list[str],
               exists=os.path.lexists) -> list[str]:
    """The existing pool copies of a share path: each disk path ``disk_map`` gives for it,
    with ``/mnt/<disk>`` swapped for ``/mnt/<pool>``. A disk prefix not under ``/mnt/<x>``
    gives none."""
    norm = os.path.normpath(share_path)
    out: list[str] = []
    for share, disk in disk_map:
        if not _under(norm, share):
            continue
        parts = disk.split("/")  # "", "mnt", "<disk>", <inner>...
        if len(parts) < 3 or parts[0] or parts[1] != "mnt" or not parts[2]:
            continue
        inner = "/".join(parts[3:])
        rest = norm if share == "/" else norm[len(share.rstrip("/")):]
        for pool in pools:
            cand = os.path.normpath(f"/mnt/{pool}/{inner}/{rest}")
            if cand not in out and exists(cand):
                out.append(cand)
    return out


def _split(raw: str | None) -> list[str]:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


def clients_from_env(env=None, timeout: float = 60.0) -> tuple[list[ArrClient], list[ArrClient]]:
    e = os.environ if env is None else env
    allow = e.get("TIERING_ARR_ALLOW_HTTP", "") in ("1", "true", "yes")

    def build(url_var: str, key_var: str) -> list[ArrClient]:
        urls, keys = _split(e.get(url_var)), _split(e.get(key_var))
        if not urls:
            return []
        if len(keys) == 1:
            keys = keys * len(urls)
        if len(keys) != len(urls):
            raise ArrError(f"{key_var} must have one key, or one per url")
        return [ArrClient(u, k, timeout=timeout, allow_http=allow) for u, k in zip(urls, keys)]

    return build("RADARR_URL", "RADARR_API_KEY"), build("SONARR_URL", "SONARR_API_KEY")


def arr_name(kind: str, c, salt: str = "") -> tuple[str, str]:
    """(name, key id) of an arr client. The name is the kind and a salted hash of the normalized
    URL; the key id a salted hash of the API key, so a record can follow an arr whose URL was
    spelled another way. Neither holds the URL or the key, and the salt (random, kept in the
    state db: arr_guard.salt) means a logged name cannot be checked against a guessed address."""
    import hashlib

    def h(*parts) -> str:
        return hashlib.sha256("|".join((salt,) + parts).encode()).hexdigest()[:10]
    base = getattr(c, "_base", None)
    key = getattr(c, "_key", None)
    return (f"{kind}-{h('url', str(base).lower() if base else f'obj{id(c)}')}",
            h("key", str(key)) if key else "")


def named_clients(env=None, salt: str = "", timeout: float = 60.0) -> list:
    """[(name, key id, client)] for every configured Radarr and Sonarr (see arr_name), so
    reordering or adding an arr in the env list never moves a saved record to another instance."""
    radarrs, sonarrs = clients_from_env(env, timeout=timeout)
    return [(*arr_name(kind, c, salt), c)
            for kind, cl in (("radarr", radarrs), ("sonarr", sonarrs)) for c in cl]


def _entry_row(ent: dict, local: str, size: int, mtime_ns: int) -> dict:
    scene = (ent.get("scene") or "").strip()
    release = scene or os.path.splitext(os.path.basename(local))[0]
    return {"title": ent.get("title"), "year": ent.get("year"), "imdb_id": ent.get("imdb_id"),
            "tvdb_id": ent.get("tvdb_id"), "season": ent.get("season"),
            "episode": ent.get("episode"), "release_name": release,
            "play_ms": ent.get("play_ms"), "kind": ent.get("kind"),
            "arr_file_id": ent.get("arr_file_id"), "alt_titles": ent.get("alt_titles"),
            "series_type": ent.get("series_type"), "air_date": ent.get("air_date"),
            "absolute": ent.get("absolute"), "major": ent.get("major"),
            "size": size, "mtime_ns": mtime_ns}


def _disk_map(env=None) -> list[tuple[str, str]]:
    e = os.environ if env is None else env
    return paths.parse_path_map(e.get("TIERING_PATH_MAP"))


def _under(path: str, prefix: str) -> bool:
    return prefix == "/" or path == prefix or path.startswith(prefix.rstrip("/") + "/")


_MNT = re.compile(r"^/mnt/([^/]+)")
_SLASHES = re.compile(r"/{2,}")


def clean_path(path: str) -> str:
    """Repeated slashes collapsed to one and ``/mnt/user0`` (the array without the cache)
    written as ``/mnt/user``. ``..`` is not resolved."""
    p = _SLASHES.sub("/", path)
    if p == "/mnt/user0" or p.startswith("/mnt/user0/"):
        p = "/mnt/user" + p[len("/mnt/user0"):]
    return p


def is_disk_path(path: str, disk_map: list[tuple[str, str]]) -> bool:
    """True when the path is not an array path: under a ``disk_map`` disk prefix, or under
    any ``/mnt/<x>`` other than ``/mnt/user`` (a disk, a named pool, ``/mnt/disks``,
    ``/mnt/remotes``...) that no map share prefix covers."""
    norm = os.path.normpath(clean_path(path))
    if any(_under(norm, d) for _s, d in disk_map):
        return True
    if any(_under(norm, sh) for sh, _d in disk_map):
        return False
    m = _MNT.match(norm)
    return bool(m) and m.group(1) != "user"


def to_share(path: str, disk_map: list[tuple[str, str]]) -> str:
    """The share path of a path under a ``disk_map`` disk prefix (the reverse of the map,
    longest disk prefix first); any other path is returned unchanged."""
    norm = os.path.normpath(path)
    best = None
    for share, disk in disk_map:
        if _under(norm, disk) and (best is None or len(disk) > len(best[1])):
            best = (share, disk)
    if best is None:
        return path
    share, disk = best
    rest = norm if disk == "/" else norm[len(disk):]
    return (share.rstrip("/") + rest) if share != "/" else rest


_ID = re.compile(r"^[0-9a-f]{16}$")
ADOPT_STATES = ("offloaded", "failed")


def _tierfs_link_id(path: str, mount: str = "") -> str | None:
    """The row id when `path` is a symlink to `<mount>/<id><ext>` (the ext being the
    path's own), else None. With no mount given only the name is checked, as ops does."""
    try:
        target = os.readlink(path)
    except OSError:
        return None
    stem, ext = os.path.splitext(os.path.basename(target))
    if not _ID.match(stem) or ext != os.path.splitext(path)[1]:
        return None
    if mount and os.path.normpath(os.path.dirname(target)) != os.path.normpath(mount):
        return None
    return stem


def _adopt_renamed(state, db, apply, local, cand, resolve, mount, out) -> bool:
    """`local` is a tierfs symlink of a row that lists another path: the arr renamed an
    offloaded file. Point the row at the new path so it can still be promoted. Returns
    True when `local` was dealt with (adopted or refused) and must not get a row of its
    own. Refuses, and keeps the file as it is, when the row's old path still holds a
    symlink to the same entry (a copy, not a rename)."""
    id = _tierfs_link_id(cand, mount)
    row = state.get(db, id) if id else None
    if row is None or row.get("lib_path") == local:
        return False
    out["renamed_skipped"] += 1  # counted as refused until it is adopted below
    if row.get("state") not in ADOPT_STATES:
        return True
    for old in resolve(row["lib_path"]) if row.get("lib_path") else []:
        if _tierfs_link_id(old, mount) == id:
            log.warning("register: two paths hold the tierfs link of row %s, not adopting", id)
            return True
    out["renamed_skipped"] -= 1
    out["renamed"] += 1
    try:
        moved = not apply or state.update_if(db, id, row["state"], lib_path=local)
    except sqlite3.IntegrityError:  # lib_path is unique and a stale row still lists this one
        log.warning("register: another row lists the new path of row %s, not adopting", id)
        moved = False  # this entry only: the files listed after it are still registered tonight
    if not moved:
        out["renamed"] -= 1
        out["renamed_skipped"] += 1
    elif apply and getattr(state, "note_only_follow", None) and row.get("lib_path"):
        try:  # a TIERING_ONLY_PATHS entry follows the row to its new path (and only that one)
            state.note_only_follow(db, row["lib_path"], local)
        except Exception as e:  # noqa: BLE001
            log.warning("register: the allowlist could not follow row %s (%s)", id, type(e).__name__)
    return True


def register(db, apply: bool, *, state=None, radarrs=None, sonarrs=None, arr_map=None,
             resolve=None, stat=os.stat, new_id=None, disk_map=None, on_pool=None) -> dict:
    """Sync rows from the arrs. Returns counts; with ``apply=False`` nothing is written.

    ``arr_map`` is ``arr=share,...`` text or a list of pairs (default: TIERING_ARR_PATH_MAP).
    ``resolve(share_path)`` returns the existing disk paths (default: from TIERING_PATH_MAP).
    ``disk_map`` is the ``(share, disk)`` pairs (default: TIERING_PATH_MAP). An arr path under
    a disk prefix is rewritten to its share path and counted as ``disk_path_mapped``; one that
    no entry can turn into a share path is skipped and counted as ``disk_path``.
    ``lib_path`` is never a disk path. ``on_pool(share_path)`` says whether a file with no
    disk copy is on a pool (default: ``pool_paths`` over ``pool_names()``).
    """
    if state is None:
        from . import state as _state
        state = _state
    if radarrs is None and sonarrs is None:
        radarrs, sonarrs = clients_from_env()
    if arr_map is None:
        arr_map = os.environ.get("TIERING_ARR_PATH_MAP")
    pmap = paths.parse_path_map(arr_map) if isinstance(arr_map, str) or arr_map is None \
        else list(arr_map)
    resolve = resolve or default_resolver()
    if disk_map is None:
        disk_map = _disk_map()
    new_id = new_id or (lambda: secrets.token_hex(8))
    if on_pool is None:
        pools = pool_names()
        on_pool = lambda p: bool(pools) and bool(pool_paths(p, disk_map, pools))  # noqa: E731
    out = {"new": 0, "updated": 0, "unchanged": 0, "skipped_state": 0, "listed": 0,
           "missing_local": 0, "on_pool": 0, "ambiguous": 0, "disk_path": 0,
           "disk_path_mapped": 0, "unlisted": 0, "errors": 0, "renamed": 0,
           "renamed_skipped": 0, "lost_replaced": 0, "kind_filled": 0,
           "applied": bool(apply)}

    listed: set[str] = set()
    complete = True
    sources = [(c, _movie_files) for c in (radarrs or [])] + \
              [(c, _episode_files) for c in (sonarrs or [])]
    for client, lister in sources:
        try:
            ents = list(lister(client))
        except ArrError as e:
            out["errors"] += 1
            complete = False
            log.warning("register: an arr did not answer (%s)", e)
            continue
        for ent in ents:
            arr_path = map_path(clean_path(str(ent["path"])), pmap)
            local = clean_path(to_share(arr_path, disk_map))  # the share path: what is stored
            if is_disk_path(local, disk_map):
                # a disk path no map entry can turn into a share path: never stored
                out["disk_path"] += 1
                log.warning("register: an arr lists a disk path no map entry covers, skipped")
                continue
            if to_share(arr_path, disk_map) != arr_path:
                out["disk_path_mapped"] += 1
            if local in listed:
                continue
            listed.add(local)
            out["listed"] += 1
            cands = list(resolve(local))
            if not cands and on_pool(local):
                out["on_pool"] += 1  # new, the mover has not put it on the array yet
                continue
            if len(cands) != 1:
                out["missing_local" if not cands else "ambiguous"] += 1
                log.warning("register: %d disk paths for a listed file, skipped", len(cands))
                continue
            if _adopt_renamed(state, db, apply, local, cands[0], resolve,
                              os.environ.get("TIERFS_MOUNT", ""), out):
                continue
            try:
                st = stat(cands[0])
            except OSError:
                out["missing_local"] += 1
                continue
            size = int(st.st_size)  # the real file, not the arr's idea of it
            want = _entry_row(ent, local, size, st.st_mtime_ns)
            imported = ent.get("imported")
            have = state.by_path(db, local)
            lost_replaced = False
            if (have is not None and have.get("state") == "failed"
                    and str(have.get("restore_note") or "").startswith("lost:")
                    and not os.path.islink(cands[0])):
                # a lost row (its file was re-requested from the arr) and a real file is at
                # its path now: release the path; the file is a normal new row
                out["lost_replaced"] += 1
                lost_replaced = True
                if apply:
                    if not state.update_if(db, have["id"], "failed", lib_path=None,
                                           restore_note="lost: re-downloaded"):
                        out["lost_replaced"] -= 1
                        out["skipped_state"] += 1
                        continue
                    state.log_event(db, have["id"], "lost_path_released", {})
                have = None
            if have is None:
                out["new"] += 1
                if apply:
                    state.upsert(db, {"id": new_id(), "lib_path": local, "state": "whole",
                                      "imported_ts": imported if imported is not None
                                      else (_now() if lost_replaced else None), **want})
                continue
            if have.get("state") != "whole":
                # only an empty kind is filled in: which arr lists the file is not a fact
                # about its bytes, and notify needs it to tell the arr after a restore
                if have.get("kind") is None and want.get("kind"):
                    out["kind_filled"] += 1
                    if apply and not state.update_if(db, have["id"], have["state"],
                                                     kind=want["kind"]):
                        out["kind_filled"] -= 1
                # what the arr numbers and names the file now (a TVDB renumber, a new alternate
                # title) is refreshed on any row: the file's own bytes and NZBs are untouched,
                # and a restore or redownload asks the arr by this identity. Only a file the
                # arr still lists at this size is the row's: a replaced file is not refreshed.
                ident = {k: v for k, v in want.items()
                         if k in ARR_IDENTITY and v is not None
                         and str(have.get(k)) != str(v)}
                # a batch import named some rows by its NZB file's key, which tells the quality
                # checks nothing of codec, HDR or source: the arr's scene name replaces that key
                # (never a real name)
                if (ent.get("scene") or "").strip() and _BATCH_KEY.match(str(have.get("release_name") or "")):
                    ident["release_name"] = want["release_name"]
                if ident and have.get("size") == size:
                    out["identity_refreshed"] = out.get("identity_refreshed", 0) + 1
                    if apply and not state.update_if(db, have["id"], have["state"], **ident):
                        out["identity_refreshed"] -= 1
                out["skipped_state"] += 1
                continue
            change = {k: v for k, v in want.items()
                      if k in REFRESHED and v is not None
                      and (have.get(k) is None or str(have.get(k)) != str(v))}
            if have.get("size") != size or have.get("mtime_ns") != st.st_mtime_ns:
                # a changed file is a different release: every fact about the old bytes goes
                change.update(size=size, mtime_ns=st.st_mtime_ns, **{k: None for k in STALE})
                change["play_ms"] = want["play_ms"]  # the new file's, or none
                # a new file is a new import: the arr's date for it, else the time we saw it
                change["imported_ts"] = imported if imported is not None else _now()
            elif imported is not None and imported > float(have.get("imported_ts") or 0):
                change["imported_ts"] = imported  # re-imported under the same size and mtime
            if not change:
                out["unchanged"] += 1
                continue
            out["updated"] += 1
            if apply and not state.update_if(db, have["id"], "whole", **change):
                out["updated"] -= 1
                out["skipped_state"] += 1

    if complete and radarrs and sonarrs:  # one arr alone does not list the other's files
        for row in state.list_files(db):
            lp = row.get("lib_path")
            if lp and lp not in listed and row.get("state") != "failed":  # a failed row's file was replaced or removed on purpose
                out["unlisted"] += 1
                log.info("register: the arrs no longer list row %s", row.get("id"))
                if apply:
                    state.log_event(db, row["id"], "register_unlisted", {})
    return out
