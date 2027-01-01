"""Plex client (GET only; the one write-like call is scan_path, a GET) and the tierfs event reader.

Env: PLEX_URL, PLEX_TOKEN. The token is sent only in the X-Plex-Token
header and is never printed or logged.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, quote, urlencode

from .register import _NoRedirect

log = logging.getLogger(__name__)
PAGE = 200
TIMEOUT = 30


class PlexError(RuntimeError):
    pass


# A client opening a title's play screen asks GET /library/metadata/<rk>?<options>. Our own reads
# (here and in switch_live) send no query, so they never count; sub-paths (children) do not either.
_PAGE_REQ = re.compile(r"\bRequest: \[[^\]]*\] GET /library/metadata/(\d+)\?")


def page_key(message):
    """The rating key a Plex log message shows a play screen opening for, else None."""
    m = _PAGE_REQ.search(message or "")
    return m.group(1) if m else None


# A client that plays says so at the press of play and then every few seconds.
_PLAY_REQ = re.compile(r"\bRequest: \[[^\]]*\] GET /:/timeline\?(\S+)")


def play_key(message):
    """The rating key a Plex log message shows being played (or loading for it) right now, else None."""
    m = _PLAY_REQ.search(message or "")
    q = parse_qs(m.group(1)) if m else {}
    rk = (q.get("ratingKey") or [""])[0]
    return rk if rk.isdigit() and (q.get("state") or [""])[0] in ("playing", "buffering") else None


def page_opens(stop=None, timeout=90, on_play=None):
    """Yield the rating key of each play-screen open, from Plex's log feed (DEBUG lines, on by
    default); `on_play(rating key)` for each report of a play. Ends, or raises, when the feed does; the
    caller reconnects."""
    base = os.environ.get("PLEX_URL", "").rstrip("/")
    token = os.environ.get("PLEX_TOKEN", "")
    if not base or not token:
        raise PlexError("PLEX_URL and PLEX_TOKEN must be set")
    req = urllib.request.Request(base + "/:/eventsource/notifications?filters=log",
                                 headers={"Accept": "text/event-stream", "X-Plex-Token": token})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for raw in r:
            if stop is not None and stop.is_set():
                return
            line = raw.decode("utf-8", "replace")
            if not line.startswith("data:"):
                continue
            try:
                msg = (json.loads(line[5:]).get("LogSentNotification") or {}).get("message")
            except (ValueError, AttributeError):
                continue
            rk = page_key(msg)
            if rk:
                yield rk
            elif on_play is not None and (rk := play_key(msg)):
                on_play(rk)


def _get(path, params=None, start=None, size=None, token=None):
    base = os.environ.get("PLEX_URL", "").rstrip("/")
    token = token or os.environ.get("PLEX_TOKEN", "")
    if not base or not token:
        raise PlexError("PLEX_URL and PLEX_TOKEN must be set")
    url = base + path
    if params:
        url += ("&" if "?" in url else "?") + params
    headers = {"Accept": "application/json", "X-Plex-Token": token}
    if start is not None:
        headers["X-Plex-Container-Start"] = str(start)
        headers["X-Plex-Container-Size"] = str(size)
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.load(r).get("MediaContainer", {})
    except urllib.error.HTTPError as e:
        raise PlexError(f"GET {path} failed: HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise PlexError(f"GET {path} failed: {type(e).__name__}") from None


def _paged(path, params=None, token=None, whole=False):
    """`whole`: a list that ends before the total Plex names is no answer (PlexError), not a short list."""
    out, start = [], 0
    while True:
        mc = _get(path, params, start, PAGE, token=token)
        rows = mc.get("Metadata") or []
        out.extend(rows)
        total = mc.get("totalSize")
        start += len(rows)
        if not rows or (total is not None and start >= total) \
                or (total is None and len(rows) < PAGE):
            if whole and total is not None and start < total:
                raise PlexError(f"GET {path} ended at {start} of {total}")
            return out


def _sections(token=None):
    return _get("/library/sections", token=token).get("Directory") or []


def _s(v):
    return None if v is None else str(v)


def _parts(row):
    return [p["file"] for m in (row.get("Media") or [])
            for p in (m.get("Part") or []) if p.get("file")]


def _durations(row):
    """Play time in ms per file: the part's own, else its media's, else the item's."""
    out = {}
    for m in row.get("Media") or []:
        for p in m.get("Part") or []:
            ms = p.get("duration") or m.get("duration") or row.get("duration")
            if p.get("file") and ms:
                try:
                    out[p["file"]] = int(ms)
                except (TypeError, ValueError):
                    pass
    return out


def _library_media(row):
    """The Media of the library files themselves: the ones whose part is not an optimized
    version Plex made (kept under its "Plex Versions" folder). An item lists them in any
    order, so the first Media can be the 720p copy of a 4K file."""
    media = row.get("Media") or []
    own = [m for m in media if not any("/plex versions/" in str(p.get("file") or "").lower()
                                       .replace("\\", "/") for p in (m.get("Part") or []))]
    return own or media


_RES_RANK = {"sd": 1, "480": 2, "576": 2, "720": 3, "1080": 4, "2k": 5, "1440": 5,
             "4k": 6, "2160": 6, "8k": 7}


def _rank(res) -> int:
    return _RES_RANK.get(str(res or "").strip().lower(), 0)


def _norm(row, section=None):
    media = _library_media(row)
    # the item stands for its files: the best resolution and the highest bitrate of them (the
    # hot set holds an item whole when ANY of its files is a 4K one or too big to stream)
    res = None
    for m in media:
        if m.get("videoResolution") and (res is None or _rank(m["videoResolution"]) > _rank(res)):
            res = m["videoResolution"]
    rates = []
    for m in media:
        try:
            rates.append((float(m["bitrate"]), m["bitrate"]))
        except (KeyError, TypeError, ValueError):
            pass
    return {
        "ratingKey": _s(row.get("ratingKey")),
        "type": row.get("type"),
        "grandparentRatingKey": _s(row.get("grandparentRatingKey")),
        "parentIndex": row.get("parentIndex"),
        "index": row.get("index"),
        "addedAt": row.get("addedAt"),
        "section": section or row.get("librarySectionTitle"),
        "videoResolution": res,
        "bitrate": max(rates, key=lambda t: t[0])[1] if rates else None,
        "files": _parts(row),
        "durations": _durations(row),
    }


def library_items():
    out = []
    for sec in _sections():
        typ = {"movie": 1, "show": 4}.get(sec.get("type"))
        if typ is None:
            continue
        for row in _paged(f"/library/sections/{sec['key']}/all", f"type={typ}"):
            out.append(_norm(row, sec.get("title")))
    return out


def play_history(since_ts):
    q = "sort=viewedAt:desc&viewedAt%3E=" + quote(str(int(since_ts)))
    out = []
    for r in _paged("/status/sessions/history/all", q):
        ts = r.get("viewedAt")
        if ts is None or ts < since_ts:
            continue
        gp = r.get("grandparentRatingKey")
        if gp is None and str(r.get("grandparentKey") or "").startswith("/library/metadata/"):
            gp = str(r["grandparentKey"]).rstrip("/").rsplit("/", 1)[-1] or None  # history rows carry grandparentKey
        out.append({"ratingKey": _s(r.get("ratingKey")),
                    "grandparentRatingKey": _s(gp),
                    "viewedAt": ts, "type": r.get("type"),
                    "accountID": _s(r.get("accountID"))})
    return out


def last_seen(rk) -> int:
    """When any account last played the item, or when it was added if that is later. Raises when Plex cannot say."""
    it = _get(f"/library/metadata/{int(rk)}")["Metadata"][0]
    plays = [int(r["viewedAt"]) for r in _paged("/status/sessions/history/all", f"metadataItemID={int(rk)}", whole=True)
             if _s(r.get("ratingKey")) == str(rk)]
    return max([int(it["addedAt"]), int(it.get("lastViewedAt") or 0)] + plays)


def sessions():
    out = []
    for r in _get("/status/sessions").get("Metadata") or []:
        files = _parts(r)
        out.append({"ratingKey": _s(r.get("ratingKey")),
                    "file": files[0] if files else None})
    return out


def accounts():
    """The server's accounts (`GET /accounts`), as a list of account ids. The system account
    (id 0) is left out. History rows carry the id of the account that played them."""
    out = []
    for a in _get("/accounts").get("Account") or []:
        i = _s(a.get("id"))
        if i is not None and i != "0":
            out.append(i)
    return out


TOKEN_TTL = 3600.0  # plex.tv is asked for the user tokens about once an hour
TOKEN_RETRY = 300.0  # and again after this long when it was unreachable
_clock = time.time  # injectable
_tok_cache: dict = {}
_NOREDIR = urllib.request.build_opener(_NoRedirect())


def _reset_cache():
    _tok_cache.clear()


OWNER_ACCOUNT = "1"  # the owner's account id on the server (0 is the system account)


def _tv_xml(path):
    """GET a plex.tv path with the owner token, which never follows a redirect."""
    tv = os.environ.get("PLEX_TV_URL", "https://plex.tv").rstrip("/")
    req = urllib.request.Request(f"{tv}{path}",
                                 headers={"X-Plex-Token": os.environ.get("PLEX_TOKEN", "")})
    with _NOREDIR.open(req, timeout=TIMEOUT) as r:
        return ET.fromstring(r.read(4 * 1024 * 1024))


def _discover_access():
    """What plex.tv says about who can play on this server now. Returns (tokens, ok, access):
    the access tokens of the users the server is shared with (ok=False when that list could
    not be read), and {account id: plex.tv gave a token} for every account other than the
    owner's that can play here: the shared users and the members of the owner's Plex Home
    (its admin is the owner). `access` is None when either list could not be read. Failures
    are logged by type only."""
    try:
        mid = _get("/").get("machineIdentifier")
        if not mid:
            return [], False, None
        root = _tv_xml(f"/api/servers/{quote(str(mid), safe='')}/shared_servers")
    except (urllib.error.URLError, OSError, ValueError, ET.ParseError, PlexError) as e:
        log.warning("plex user discovery failed: %s", type(e).__name__)
        return [], False, None
    toks, access = [], {}
    for el in root.iter("SharedServer"):
        t, uid = el.get("accessToken"), _s(el.get("userID"))
        if t:
            toks.append(t)
        if uid is not None:
            access[uid] = access.get(uid, False) or bool(t)
    try:
        home = _tv_xml("/api/home/users")
    except (urllib.error.URLError, OSError, ValueError, ET.ParseError) as e:
        log.warning("plex home users read failed: %s", type(e).__name__)
        return toks, True, None
    for u in home.iter("User"):
        uid = _s(u.get("id"))
        if uid is not None and u.get("admin") not in ("1", "true"):
            access.setdefault(uid, False)
    return toks, True, access


def _discover():
    """Access tokens plex.tv lists for the users this server is shared with. Returns
    (tokens, ok). A failure is logged by type only and reads as ok=False."""
    toks, ok, _ = _discover_access()
    return toks, ok


def _user_tokens():
    """Tokens of the accounts other than the owner's: PLEX_USER_TOKENS (comma list), plus
    the access tokens plex.tv lists for the users this server is shared with (cached for an
    hour). On Deck and in-progress are per account and the server only answers for the token
    it is given, so every account that can play here needs a token.

    The server's account list also keeps every account that ever used it (removed shares, old
    guests). Which accounts can play here now comes from plex.tv: the shared users and the
    members of the owner's Plex Home; the rest are left out. Raises PlexError, so a partial
    answer never reads as 'idle', when an account that can play here has no token
    (PLEX_USER_TOKENS supplies tokens plex.tv does not give, PLEX_IGNORE_ACCOUNTS lists ids to
    leave out), or, when plex.tv cannot be read or discovery is off, when the server has more
    accounts than tokens."""
    owner = os.environ.get("PLEX_TOKEN", "")
    env = [t.strip() for t in os.environ.get("PLEX_USER_TOKENS", "").split(",") if t.strip()]
    toks, found, access = list(env), [], None
    if os.environ.get("PLEX_DISCOVER_USERS", "1") != "0":
        key = (os.environ.get("PLEX_URL", ""), owner)
        hit = _tok_cache.get(key)
        now = _clock()
        if hit is None or hit[0] < now:
            got, ok, acc = _discover_access()
            good = ok and acc is not None
            hit = _tok_cache[key] = (now + (TOKEN_TTL if good else TOKEN_RETRY), got, acc)
        found, access = hit[1], hit[2]
        toks += found
    seen, out = {owner}, []
    for t in toks:
        if t not in seen:
            seen.add(t)
            out.append(t)
    ignore = {i.strip() for i in os.environ.get("PLEX_IGNORE_ACCOUNTS", "").split(",") if i.strip()}
    need = [a for a in accounts() if a not in ignore]
    if access is None:
        if len(need) > 1 + len(out):
            raise PlexError(f"the server has {len(need)} accounts but only {1 + len(out)} tokens "
                            "(set PLEX_USER_TOKENS, or PLEX_IGNORE_ACCOUNTS for accounts to skip)")
        return out
    lacking = [a for a in need if a != OWNER_ACCOUNT and a in access and not access[a]]
    spare = len([t for t in out if t not in set(found)])  # PLEX_USER_TOKENS beyond plex.tv's
    if len(lacking) > spare:
        raise PlexError(f"{len(lacking)} accounts that can play on this server have no token "
                        f"and {spare} extra tokens are set (set PLEX_USER_TOKENS, or "
                        "PLEX_IGNORE_ACCOUNTS for accounts to skip)")
    return out


def _all_tokens():
    return [None] + _user_tokens()  # None = the owner token from the environment


def on_deck():
    """On Deck of every account: the union of each token's `/library/onDeck`."""
    out, seen = [], set()
    for t in _all_tokens():
        for r in _paged("/library/onDeck", token=t):
            rk = _s(r.get("ratingKey"))
            if rk not in seen:
                seen.add(rk)
                out.append({"ratingKey": rk})
    return out


def in_progress():
    """Items with a resume point for any account: each token's `inProgress` listing, merged
    per item (the latest play, the largest offset)."""
    got = {}
    for t in _all_tokens():
        for sec in _sections(token=t):  # the sections this account can see
            typ = {"movie": 1, "show": 4}.get(sec.get("type"))  # 4 = episodes, not shows
            if typ is None:
                continue
            path = f"/library/sections/{sec['key']}/all"
            for r in _paged(path, urlencode({"type": typ, "inProgress": 1}), token=t):
                if (r.get("viewOffset") or 0) > 0:
                    rk = _s(r.get("ratingKey"))
                    cur = got.get(rk)
                    row = {"ratingKey": rk, "viewedAt": r.get("lastViewedAt"),
                           "viewOffset": r["viewOffset"]}
                    if cur is not None:
                        row["viewedAt"] = max(row["viewedAt"] or 0, cur["viewedAt"] or 0) or None
                        row["viewOffset"] = max(row["viewOffset"], cur["viewOffset"])
                    got[rk] = row
    return list(got.values())


def scan_path(folder):
    """Ask Plex for a partial scan of `folder` (a path as Plex sees it): the section whose
    location holds it, `GET /library/sections/<key>/refresh?path=<folder>`. Returns the
    section's title, or None when no section holds the folder. The token is sent in the
    header only; the answer has no body to parse."""
    base = os.environ.get("PLEX_URL", "").rstrip("/")
    token = os.environ.get("PLEX_TOKEN", "")
    if not base or not token:
        raise PlexError("PLEX_URL and PLEX_TOKEN must be set")
    folder = os.path.normpath(str(folder))
    best = None
    for sec in _sections():
        for loc in sec.get("Location") or []:
            root = os.path.normpath(str(loc.get("path") or ""))
            if root and (folder == root or folder.startswith(root.rstrip("/") + "/")) \
                    and (best is None or len(root) > best[0]):
                best = (len(root), sec)
    if best is None:
        return None
    sec = best[1]
    url = f"{base}/library/sections/{quote(str(sec['key']), safe='')}/refresh?" + \
        urlencode({"path": folder})
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "X-Plex-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            r.read(1024)
    except urllib.error.HTTPError as e:
        raise PlexError(f"scan failed: HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise PlexError(f"scan failed: {type(e).__name__}") from None
    return sec.get("title")


def _call(path, params):
    """A GET whose answer has no body worth parsing (scrobble, progress)."""
    base = os.environ.get("PLEX_URL", "").rstrip("/")
    token = os.environ.get("PLEX_TOKEN", "")
    if not base or not token:
        raise PlexError("PLEX_URL and PLEX_TOKEN must be set")
    req = urllib.request.Request(f"{base}{path}?{urlencode(params)}",
                                 headers={"Accept": "application/json", "X-Plex-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            r.read(1024)
    except urllib.error.HTTPError as e:
        raise PlexError(f"GET {path} failed: HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise PlexError(f"GET {path} failed: {type(e).__name__}") from None


DETECT_KINDS = ("credits", "voiceActivity", "intro")


def detect(rk, kinds):
    """Ask Plex to run the checks `kinds` again for one item, forced and as if by hand: the only write this module
    makes (PUT /library/metadata/<digits>/credits|voiceActivity|intro?force=1&manual=1); anything else is refused."""
    base = os.environ.get("PLEX_URL", "").rstrip("/")
    token = os.environ.get("PLEX_TOKEN", "")
    if not base or not token:
        raise PlexError("PLEX_URL and PLEX_TOKEN must be set")
    if not re.fullmatch(r"[0-9]+", str(rk)) or any(k not in DETECT_KINDS for k in kinds):
        raise PlexError("detect: not an item or a check")
    for k in kinds:
        req = urllib.request.Request(f"{base}/library/metadata/{rk}/{k}?force=1&manual=1", method="PUT",
                                     headers={"Accept": "application/json", "X-Plex-Token": token})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                r.read(1024)
        except urllib.error.HTTPError as e:
            raise PlexError(f"detect {k} failed: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise PlexError(f"detect {k} failed: {type(e).__name__}") from None


def has_intro(rk):
    """(is an episode, has an intro marker)"""
    md = (_get(f"/library/metadata/{quote(str(rk), safe='')}", {"includeMarkers": 1}).get("Metadata") or [{}])[0]
    return md.get("type") == "episode", any(m.get("type") == "intro" for m in md.get("Marker") or [])


class WatchState:
    """The watched flag and resume point of a library item, carried over when a file swap gives
    the item another ratingKey (`substitute.settle_plex`). Same name, same item: nothing to do.
    Every call is made with the server's token, so what is carried over is the server owner's
    watched flag and resume point; another user's state does not move with it."""

    @staticmethod
    def snapshot(rk):
        md = (_get(f"/library/metadata/{quote(str(rk), safe='')}").get("Metadata") or [None])[0]
        if not md:
            return None
        return {"viewCount": int(md.get("viewCount") or 0), "viewOffset": int(md.get("viewOffset") or 0)}

    @staticmethod
    def rating_key_of(path):
        for it in library_items():
            if path in (it.get("files") or []):
                return it["ratingKey"]
        return None

    @staticmethod
    def rating_keys(paths):
        """{path: ratingKey} for the given file paths, from ONE listing of the library."""
        want, out = set(paths), {}
        for it in library_items():
            for f in it.get("files") or []:
                if f in want:
                    out[f] = it["ratingKey"]
        return out

    @staticmethod
    def apply(rk, state):
        ident = "com.plexapp.plugins.library"
        if state.get("viewCount"):
            _call("/:/scrobble", {"key": rk, "identifier": ident})
        if state.get("viewOffset"):
            _call("/:/progress", {"key": rk, "identifier": ident,
                                  "time": int(state["viewOffset"]), "state": "stopped"})


def read_tierfs_events(path, since_ts, id_to_rk):
    """Return {ratingKey: latest ts} for ids with a want event at or
    after since_ts. Reads `path` and rotated `path.1`..`path.3`; skips lines
    it cannot parse and files it cannot read."""
    found = {}
    for p in [str(path)] + [f"{path}.{i}" for i in (1, 2, 3)]:
        try:
            fh = open(p, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                try:
                    e = json.loads(line)
                    if e.get("ev") != "want":
                        continue
                    ts = float(e["ts"])
                    rk = id_to_rk.get(e.get("id"))
                except (ValueError, TypeError, KeyError, AttributeError):
                    continue
                if rk is None or ts < since_ts:
                    continue
                rk = str(rk)
                found[rk] = max(ts, found.get(rk, 0.0))
    return found
