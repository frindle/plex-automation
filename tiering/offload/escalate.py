"""Self-escalation: report a repeated failure to the home lab queue.

When an indexer's answer stops matching what the client reads (not XML any more, or a
feed whose items the client cannot use), the client can only log it and go on.  With
``ESCALATION_QUEUE_URL``, ``ESCALATION_QUEUE_TOKEN`` and ``ESCALATION_REPO`` all set, a
:class:`Reporter` also counts the failure and posts a small report to the queue's
``/api/escalations``, which may turn it into a fix task.  Any of them unset: nothing is
sent.  Even with all three set nothing leaves the process until ``ESCALATION_MODE=on``: the
default is ``dry`` (count, persist and log what would be sent) and ``off`` stops all of it.

What leaves the process is safe by construction.  A report holds a fixed signal name, a
count, two calendar days and the *shape* of the answer: tag and attribute names from a
fixed list (anything else is written ``x``), never an attribute value, text, URL, key or
indexer name.  The queue scans each report again and refuses it whole if anything looks
private.

A report is posted when its count reaches 1, 3, 10, 30 or 100 (not before the lane's
``min_count``), so one bad night costs a handful of small requests at most.  The count is
kept in a state file (read, merged and written under a file lock), so a restart does not start it
again, and a fingerprint the queue refused (422, private) is never sent again.  A network error
or 5xx is retried later (10 minutes, doubling to a day); 400, 401 and 422 are not
retried until the next count step.  ``first_day`` never goes back more than 59 days.  Rows not
seen for 59 days expire, and a component keeps 20 live fingerprints (the least recently seen goes).
Only a code-fixable report in a local lane carries a pointer and a fixture; a needs-a-person
report never asks for a fix task.  Nothing here raises: a failed report must
never fail the work that noticed the problem.

Components (the intake registers the same names):

* local lanes, where a fix task may be filed: ``newznab``, ``arr-api``, ``mediainfo``.  Each has a
  pointer (files, fn, test), a fixture directory and ``min_count`` 3.
* notify-only lanes, where a person acts: ``plex-api``, ``title-match``, ``tiering-move``,
  ``tierfs``, ``purge-guard``, ``app-auth``, ``speed-cap``.

``error_class`` is ``code-fixable`` or ``needs-a-person``.  Never reported: timeouts, 5xx,
arr outages (outage_tick owns those) and a full disk.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

try:
    import fcntl
except ImportError:  # not POSIX: no file lock
    fcntl = None

log = logging.getLogger(__name__)

ROUTE = "/api/escalations"
POST_AT = (1, 3, 10, 30, 100)
MAX_KINDS = 20  # live (not refused) fingerprints kept per component; the least recently seen goes first
MAX_REFUSED = 200  # fingerprints the queue refused (422), kept so they are never sent again
WINDOW_DAYS = 59  # the intake takes first_day and last_day within 60 days; rows older than this expire
BACKOFF_S = 600.0  # after a network error or 5xx, the next try waits this, doubling, up to a day
BACKOFF_MAX_S = 86400.0
MAX_SHAPE_LINES = 60
MAX_DEPTH = 6

# Names a shape may keep: RSS and newznab element and attribute names.
NAMES = frozenset("""
rss channel item title guid link comments pubDate category description enclosure attr response
error caps server limits searching search tv-search movie-search categories subcat
name value url length type isPermaLink code offset total version available supportedParams
max default id
""".split())
# Values of a newznab ``name=`` attribute that are part of the format, not data.
ATTR_NAMES = frozenset("""
size category guid files grabs usenetdate password imdb imdbid tvdbid tmdbid rageid season episode
resolution video audio poster group nfo coverurl
""".split())
# Key names a JSON shape may keep (arr and Plex field names); any other key is written ``x``, so a map keyed
# by a title, a path or an id leaks nothing.
JSON_KEYS = frozenset("""
id title name path size year status state type message version records page pageSize totalRecords sortKey
sortDirection error errors level time source added monitored hasFile movieFile episodeFile series season
seasonNumber episodeNumber episode seasons statistics quality quality_ revision resolution mediaInfo videoCodec
audioCodec runTime relativePath folder tmdbId tvdbId imdbId qualityProfileId profileId rootFolderPath
languages language customFormats episodeFileCount sizeOnDisk releaseGroup sceneName dateAdded overview
downloadId protocol indexer seeders leechers age ageHours approved rejected rejections MediaContainer
Metadata Media Part Stream Directory Video Location key ratingKey guid librarySectionID librarySectionTitle
duration container file bitrate width height videoResolution audioChannels codec streamType index
addedAt updatedAt viewCount lastViewedAt originallyAvailableAt summary tagline studio contentRating
rating audienceRating size_ identifier machineIdentifier friendlyName platform platformVersion
product productVersion sessions Session Player User Part Genre Role Director Writer Country Collection
allowSync Hub Setting hubKey totalSize offset limit data results items records_ count
""".split())
_JSON_KEY = re.compile(r"\A[A-Za-z][A-Za-z0-9_]{0,31}\Z")
_LOCAL = re.compile(r"\A(?:\{[^}]*\})?(.*)\Z", re.S)


def _name(raw: str) -> str:
    local = _LOCAL.match(raw or "").group(1)
    return local if local in NAMES else "x"


def _node(el, depth: int, lines: list) -> None:
    if len(lines) >= MAX_SHAPE_LINES:
        return
    attrs = []
    for k in sorted(el.attrib):
        n = _name(k)
        v = el.attrib[k]
        attrs.append("%s=%s" % (n, v) if n == "name" and v in ATTR_NAMES else n)
    text = "text" if (el.text or "").strip() else ""
    lines.append("%s%s%s%s" % ("  " * depth, _name(el.tag), "".join(" @" + a for a in attrs), " " + text if text else ""))
    if depth >= MAX_DEPTH:
        return
    seen: dict = {}
    for child in el:
        # the first two of each kind of child show the structure; the rest only repeat it
        key = (_name(child.tag), child.get("name") if child.get("name") in ATTR_NAMES else None)
        seen[key] = seen.get(key, 0) + 1
        if seen[key] <= 2:
            _node(child, depth + 1, lines)


def shape_of(raw: bytes) -> str:
    """The structure of an indexer's answer with every value left out."""
    data = bytes(raw or b"")[: 8 * 1024 * 1024]
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError):
        head = data.lstrip()[:64].lower()
        if not head:
            kind = "empty"
        elif head.startswith((b"<!doctype html", b"<html")):
            kind = "html page"
        elif head.startswith((b"{", b"[")):
            kind = "json"
        elif head.startswith(b"<"):
            kind = "broken xml"
        else:
            kind = "other"
        return "not xml: %s\n" % kind
    lines: list = []
    _node(root, 0, lines)
    return "\n".join(lines) + "\n"


def json_key(k) -> str:
    """A JSON key as it may appear in a shape: only a known field name, else ``x``."""
    k = str(k)
    return k if k in JSON_KEYS and _JSON_KEY.match(k) else "x"


def shape_of_json(raw: bytes) -> str:
    """The structure of a JSON answer with every value left out: key names (clipped, sanitized)
    and value types only."""
    data = bytes(raw or b"")[: 8 * 1024 * 1024]
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError):
        head = data.lstrip()[:16].lower()
        kind = ("empty" if not head else "html page" if head.startswith((b"<!doctype html", b"<html"))
                else "broken json" if head.startswith((b"{", b"[")) else "other")
        return "not json: %s\n" % kind
    lines: list = []

    def walk(v, depth):
        if len(lines) >= MAX_SHAPE_LINES:
            return
        pad = "  " * depth
        if isinstance(v, dict):
            seen_x = set()
            for k in sorted(v, key=str)[:12]:
                name = json_key(k)
                if name == "x":  # one line per value type for the keys that are not field names
                    if type(v[k]).__name__ in seen_x:
                        continue
                    seen_x.add(type(v[k]).__name__)
                lines.append("%s%s: %s" % (pad, name, type(v[k]).__name__))
                if depth < 3 and isinstance(v[k], (dict, list)):
                    walk(v[k], depth + 1)
        elif isinstance(v, list) and v:
            lines.append("%s[0]: %s" % (pad, type(v[0]).__name__))
            if depth < 3 and isinstance(v[0], (dict, list)):
                walk(v[0], depth + 1)

    lines.append(type(doc).__name__)
    walk(doc, 1)
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- sanitizing

_SECRET = re.compile(r"(?i)\b(?:api[-_ ]?key|token|passw(?:or)?d|secret|auth\w*)\b\s*[=:]\s*\S+|\bbearer\s+\S+")
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+")
_EMAIL = re.compile(r"\S+@\S+\.\S+")
_PATH = re.compile(r"(?:[A-Za-z]:)?(?:/[^/\n]+){2,}/?|~/\S+|\b[\w.-]+/[\w.-]+(?:/[\w.-]+)+")
_HOST = re.compile(r"(?i)\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b|\b(?:\d{1,3}\.){3}\d{1,3}\b")
_LONG = re.compile(r"\b[A-Za-z0-9_-]{24,}\b")


def sanitize(text: str) -> str:
    """No URL, path, host, e-mail, key or token; every digit becomes 0."""
    t = str(text)
    for rx, rep in ((_SECRET, "x"), (_URL, "x"), (_EMAIL, "x"), (_PATH, "x"), (_HOST, "x"), (_LONG, "x")):
        t = rx.sub(rep, t)
    return re.sub(r"\d", "0", t)


# --------------------------------------------------------------------------- lanes

CODE_FIXABLE = "code-fixable"
NEEDS_PERSON = "needs-a-person"
FIXTURE_DIR = "tests/fixtures/escalations"
MIN_COUNT_LOCAL = 3
SIGNAL_RE = re.compile(r"\A[a-z0-9-]{1,48}\Z")
_FILE_RE = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_./-]*\Z")
FIXABLE_KINDS = ("selector", "parse", "schema", "logic")
PERSON_KINDS = ("auth", "captcha", "money", "account", "policy", "rate-limit")
# older callers name the kind; the queue wants the class
_CLASS_OF = {**{k: CODE_FIXABLE for k in FIXABLE_KINDS}, **{k: NEEDS_PERSON for k in PERSON_KINDS},
             CODE_FIXABLE: CODE_FIXABLE, NEEDS_PERSON: NEEDS_PERSON}

# component -> lane settings.  ``default_file`` is the pointer.files a report carries when the caller names none.
LANES = {
    "newznab": {"lane": "local", "default_file": "tiering/offload/newznab.py", "fn": "NewznabClient._parse",
                "test": "tiering/offload/tests/test_escalate.py",
                "fixture": FIXTURE_DIR + "/newznab-default.txt"},
    "arr-api": {"lane": "local", "default_file": "tiering/offload/register.py", "fn": "ArrClient._send",
                "test": "tiering/offload/tests/test_escalate_arr_api.py",
                "fixture": FIXTURE_DIR + "/arr-api-default.txt"},
    "mediainfo": {"lane": "local", "default_file": "arr_health.py", "fn": "mediainfo_error_paths",
                  "test": "tests/unit/test_escalate_mediainfo.py",
                  "fixture": FIXTURE_DIR + "/mediainfo-default.txt"},
    **{c: {"lane": "notify"} for c in ("plex-api", "title-match", "tiering-move", "tierfs", "purge-guard",
                                       "app-auth", "speed-cap")},
}
COMPONENTS = tuple(LANES)
LOCAL_COMPONENTS = tuple(c for c, v in LANES.items() if v["lane"] == "local")

# What is never reported: outages and resource exhaustion are owned elsewhere (outage_tick, the disk alerts).
_NEVER = re.compile(r"timeout|timed-out|5xx|outage|unreachable|disk-full|no-space|enospc|connection-refused")


def min_count(component: str) -> int:
    return MIN_COUNT_LOCAL if (LANES.get(component) or {}).get("lane") == "local" else 1


def is_reportable(signal: str) -> bool:
    return bool(SIGNAL_RE.match(signal or "")) and not _NEVER.search(signal)


def classify_status(status: int):
    """(error_class, signal) for an HTTP status worth a report, else None (5xx and the rest are not)."""
    if status in (401, 403):
        return NEEDS_PERSON, "auth-refused"
    if status == 429:
        return NEEDS_PERSON, "rate-limited"
    return None


def classify_exception(exc: BaseException):
    """None for what is never reported (timeouts, connection loss, a full disk); otherwise
    (code-fixable, a signal) for an exception a handler keeps raising."""
    import errno
    import socket
    if isinstance(exc, (TimeoutError, socket.timeout, ConnectionError)):
        return None
    if re.search(r"(?i)unreachable|timed out|timeout|status 5\d\d|no space", str(exc)):
        return None
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in (errno.ENOSPC, errno.EDQUOT):
        return None
    return CODE_FIXABLE, "handler-raises"


class _Label(str):
    """A fixed word chosen by this code (an exception class, "status 000"), not data from outside."""


def fingerprint(*parts: str) -> str:
    """sha256 of the parts joined with ``|`` (component|signal|shape), as hex."""
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


_OPENER = urllib.request.build_opener(type("_NoRedirect", (urllib.request.HTTPRedirectHandler,), {
    "redirect_request": lambda self, *a, **kw: None}))  # the Bearer header must not follow a redirect


class Reporter:
    """Counts failures by signal and shape and posts the ones that are due.

    ``mode``: ``on`` posts, ``dry`` counts, persists and logs what would be posted, ``off`` does nothing.
    ``state_path``: where counts and refused fingerprints are kept across restarts (None: in memory only).
    The file is shared by components and processes: every write holds a file lock and merges what is on disk."""

    def __init__(self, repo: str, component: str, url: str, token: str, *, opener=None,
                 today=lambda: dt.date.today().isoformat(), timeout: float = 5.0, mode: str = "dry",
                 state_path: str | None = None, retries: int = 2, sleep=time.sleep, now=time.time,
                 background: bool = False):
        self.background = background  # True: the POST runs in a daemon thread, so a note never blocks its caller
        self._threads: list = []
        self.repo, self.component = repo, component
        self.url, self.token = url.rstrip("/") + ROUTE, token
        self.mode = mode if mode in ("on", "dry", "off") else "dry"
        self._open = opener or _OPENER.open
        self._today, self._timeout, self._now = today, timeout, now
        self._path, self._retries, self._sleep = state_path, max(0, retries), sleep
        self._mu = threading.Lock()
        self._rows: dict = {}
        self._dropped: set = set()  # rows this process expired or evicted: not to be merged back from disk
        self._inflight: set = set()
        self._load()

    # ---- persistence
    @staticmethod
    def _merge(a: dict, b: dict) -> dict:
        """Two views of one fingerprint (this process and the file): the larger count, a refusal kept."""
        out = dict(a)
        out["count"] = max(int(a.get("count", 0)), int(b.get("count", 0)))
        if "posted" in a or "posted" in b:
            out["posted"] = max(int(a.get("posted", 0)), int(b.get("posted", 0)))
        out["first"] = min(a.get("first") or b.get("first") or "", b.get("first") or a.get("first") or "")
        out["last"] = max(a.get("last") or "", b.get("last") or "")
        if a.get("refused") or b.get("refused"):
            out["refused"] = True
            out.pop("pending", None)
            out.pop("retry_at", None)
        return out

    def _day_ago(self, days: int) -> str:
        return (dt.date.fromisoformat(self._today()) - dt.timedelta(days=days)).isoformat()

    def _expire(self) -> None:
        """Drop rows not seen for the intake's window, and the oldest refused ones past MAX_REFUSED."""
        try:
            cut = self._day_ago(WINDOW_DAYS)
            for k in [k for k, r in self._rows.items() if not r.get("refused") and (r.get("last") or "") < cut]:
                self._rows.pop(k)
                self._dropped.add(k)
            refused = sorted((k for k, r in self._rows.items() if r.get("refused")),
                             key=lambda k: self._rows[k].get("last") or "")
            for k in refused[: max(0, len(refused) - MAX_REFUSED)]:
                self._rows.pop(k)
                self._dropped.add(k)
        except Exception:  # noqa: BLE001
            pass

    def _own(self, rows) -> dict:
        return {k: v for k, v in (rows or {}).items() if isinstance(v, dict) and isinstance(v.get("count"), int)
                and k.startswith(self.component + ":")}

    def _load(self) -> None:
        if not self._path:
            return
        try:
            with open(self._path) as fh:
                data = json.load(fh)
            self._rows = self._own(data.get("rows") if isinstance(data, dict) else None)
        except (OSError, ValueError):
            self._rows = {}
        self._expire()

    def _save(self) -> None:
        """Read, merge and replace the state file under an exclusive lock (other components and processes
        write it too).  Called with ``self._mu`` held."""
        if not self._path:
            return
        lock = tmp = None
        try:
            d = os.path.dirname(os.path.abspath(self._path))
            if fcntl is not None:
                lock = open(self._path + ".lock", "a")
                fcntl.flock(lock, fcntl.LOCK_EX)
            keep: dict = {}
            disk: dict = {}
            try:
                with open(self._path) as fh:
                    cur = json.load(fh)
                rows = cur.get("rows") or {}
                keep = {k: v for k, v in rows.items() if not k.startswith(self.component + ":")}
                disk = self._own(rows)
            except (OSError, ValueError, AttributeError):
                pass
            for k, v in disk.items():  # another process of this component wrote it: take its view in
                if k in self._rows:
                    self._rows[k] = self._merge(self._rows[k], v)
                elif k not in self._dropped:
                    self._rows[k] = v
            keep.update(self._rows)
            fd, tmp = tempfile.mkstemp(prefix=".esc", dir=d)
            with os.fdopen(fd, "w") as fh:
                json.dump({"rows": keep}, fh, sort_keys=True)
            os.replace(tmp, self._path)
        except Exception as exc:  # noqa: BLE001
            log.info("escalation: state not saved (%s)", type(exc).__name__)
            if tmp:  # on a full disk every note would leave one more file behind
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        finally:
            if lock is not None:
                lock.close()  # closing releases the flock

    # ---- entry points
    def note_status(self, status: int, signal: str | None = None, raw: bytes = b"") -> bool:
        """An HTTP status from an app.  Only 401/403 and 429 are reported."""
        try:
            c = classify_status(int(status))
            return bool(c) and self.note(c[0], signal or c[1], raw or _Label("status %d" % int(status)))
        except Exception:  # noqa: BLE001
            return False

    def note_not_json(self, raw: bytes, fn: str | None = None) -> bool:
        """An app answered something that is not JSON.  A login page (an auth proxy in front) needs a
        person; anything else is a code-fixable schema fault."""
        try:
            raw = bytes(raw or b"")
            if shape_of_json(raw).startswith("not json: html page"):
                return self.note(NEEDS_PERSON, "auth-refused", _Label("login page"))
            return self.note("schema", "answer-not-json", raw, fn=fn)
        except Exception:  # noqa: BLE001
            return False

    def note_exception(self, exc: BaseException, fn: str | None = None, files=None, signal: str | None = None) -> bool:
        """A handler raised.  Counted by exception class only (no message, no traceback)."""
        try:
            c = classify_exception(exc)
            if c is None:
                return False
            return self.note(c[0], signal or c[1], _Label(type(exc).__name__), fn=fn, files=files)
        except Exception:  # noqa: BLE001
            return False

    def note(self, error_class: str, signal: str, raw: bytes, *, fn: str | None = None, files=None) -> bool:
        """Count one failure.  True when a report was posted and accepted (never True in dry mode)."""
        try:
            return self._note(error_class, signal, raw, fn, files)
        except Exception as exc:  # never the caller's problem
            log.info("escalation: component=%s signal=%s not sent (%s)", self.component, signal, type(exc).__name__)
            return False

    def _pointer(self, fn, files):
        lane = LANES.get(self.component) or {}
        if lane.get("lane") != "local":
            return None
        fl = [f for f in (files or []) if isinstance(f, str) and _FILE_RE.match(f) and ".." not in f][:4]
        return {"files": fl or [lane["default_file"]], "fn": (fn if fn and _FILE_RE.match(fn) else lane["fn"]),
                "test": lane["test"]}

    def _note(self, error_class, signal, raw, fn, files) -> bool:
        cls = _CLASS_OF.get(error_class)
        if self.mode == "off" or cls is None or self.component not in LANES or not is_reportable(signal):
            return False
        kind = error_class if error_class in _CLASS_OF and error_class not in (CODE_FIXABLE, NEEDS_PERSON) else ""
        if isinstance(raw, _Label):
            shape = sanitize(str(raw)[:48]) + "\n"
        else:
            raw = bytes(raw or b"")
            xmlish = raw[:1] == b"<" or not raw or self.component == "newznab"
            shape = shape_of(raw) if xmlish else shape_of_json(raw)
        shape = sanitize(shape)
        fp = fingerprint(self.component, signal, shape)
        key = "%s:%s" % (self.component, fp)
        with self._mu:
            row = self._rows.get(key)
            if row is None:
                self._expire()
                live = sorted((k for k, r in self._rows.items() if not r.get("refused")),
                              key=lambda k: self._rows[k].get("last") or "")
                for k in live[: max(0, len(live) - MAX_KINDS + 1)]:  # make room: the least recently seen goes
                    self._rows.pop(k)
                    self._dropped.add(k)
                row = self._rows[key] = {"count": 0, "first": self._today()}
                self._dropped.discard(key)
            if row.get("refused"):  # the queue answered 422 once: never again
                return False
            row["count"] += 1
            row["last"] = self._today()
            n = row["count"]
            retry_due = bool(row.get("pending")) and self._now() >= float(row.get("retry_at") or 0)
            if row.get("queued") and key not in self._inflight:
                row.pop("queued", None)
                retry_due = True
            due = n >= min_count(self.component) and (n in POST_AT or retry_due) and key not in self._inflight
            if not due:
                if n >= min_count(self.component) and n in POST_AT and key in self._inflight:
                    row["queued"] = True  # a step reached while its POST is in flight: send on the next note
                self._save()
                return False
            # the intake takes days within 60 of today: a row older than that is sent as if it began 59 days ago
            first = max(row["first"], self._day_ago(WINDOW_DAYS))
            body = {"repo": self.repo, "component": self.component, "error_class": cls,
                    "signal": signal, "fingerprint": fp, "count": n,
                    "first_day": first, "last_day": row["last"],
                    "fields": {"answer": sanitize(shape.split("\n", 1)[0])[:160]}}
            if kind:
                body["fields"]["kind"] = kind
            ptr = self._pointer(fn, files) if cls == CODE_FIXABLE else None  # a person acts on the rest: no task
            if ptr is not None:
                body["pointer"] = ptr
                body["fixture"] = {"name": "%s-%s.txt" % (signal, fp[:8]), "text": shape[:16000]}
            if self.mode == "dry":
                log.info("escalation (dry): component=%s signal=%s count=%d class=%s", self.component, signal, n, cls)
                self._save()
                return False
            self._inflight.add(key)
            self._save()
        if self.background:
            t = threading.Thread(target=self._send, args=(key, body, n, signal), daemon=True, name="escalation-post")
            with self._mu:
                self._threads = [x for x in self._threads if x.is_alive()] + [t]
            t.start()
            return False  # handed off: the outcome is logged by the thread
        return self._send(key, body, n, signal)

    def drain(self, timeout: float = 10.0) -> None:
        """Wait for background posts (tests, shutdown)."""
        with self._mu:
            ts = list(self._threads)
        for t in ts:
            t.join(timeout)

    def _send(self, key, body, n, signal) -> bool:
        # the POST (and its retries) runs outside the lock: other threads keep counting meanwhile
        try:
            ok, refused, retry = self._post(body)
        finally:
            with self._mu:
                self._inflight.discard(key)
        with self._mu:
            row = self._rows.get(key)
            if row is not None:
                if ok:
                    row["posted"] = n
                if retry:  # network error or 5xx: try again later, backing off up to a day
                    fails = int(row.get("fails", 0)) + 1
                    row.update(pending=True, fails=fails,
                               retry_at=self._now() + min(BACKOFF_S * 2 ** (fails - 1), BACKOFF_MAX_S))
                else:  # accepted, or an answer a retry cannot change (400, 401, 422)
                    for k in ("pending", "fails", "retry_at"):
                        row.pop(k, None)
                if refused:
                    row["refused"] = True
                    self._expire()
                self._save()
        log.info("escalation: component=%s signal=%s count=%d sent=%s", self.component, signal, n, ok)
        return ok

    def _post(self, body: dict):
        """(accepted, refused, retry_later).  Retries within the call only network errors and 5xx; 400, 401,
        422 are final (retry_later False) and a later note does not send again until the next count step."""
        data = json.dumps(body).encode()
        status = 0
        for attempt in range(self._retries + 1):
            req = urllib.request.Request(self.url, data=data, method="POST", headers={
                "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            try:
                with self._open(req, timeout=self._timeout) as res:
                    status = int(res.status)
            except urllib.error.HTTPError as e:
                status = e.code
            except Exception as exc:  # noqa: BLE001  # network error
                status = 0
                log.info("escalation: post failed (%s)", type(exc).__name__)
            if 200 <= status < 300:
                return True, False, False
            if status == 422:
                return False, True, False
            if 0 < status < 500:
                return False, False, False
            if attempt < self._retries:
                self._sleep(0.5 * 2 ** attempt)
        return False, False, True


def from_env(component: str, env=None, **kw) -> Reporter | None:
    """A reporter when the three settings are present and the component is registered, else None
    (the default: off).  ``ESCALATION_MODE``: ``on`` sends, ``dry`` (the default once the settings are
    present) only counts and logs, ``off`` disables.  ``ESCALATION_STATE`` is the counts file (default
    ``escalation_state.json`` beside ``TIERING_DB`` when that is set)."""
    e = os.environ if env is None else env
    if component not in LANES:
        return None
    mode = (e.get("ESCALATION_MODE") or "dry").strip().lower()
    if mode not in ("on", "dry"):
        return None
    url = (e.get("ESCALATION_QUEUE_URL") or "").strip()
    token = (e.get("ESCALATION_QUEUE_TOKEN") or "").strip()
    repo = (e.get("ESCALATION_REPO") or "").strip()
    if not (url and token and repo) or not url.startswith(("http://", "https://")):
        return None
    state = (e.get("ESCALATION_STATE") or "").strip()
    if not state and e.get("TIERING_DB"):
        state = os.path.join(os.path.dirname(os.path.abspath(e["TIERING_DB"])), "escalation_state.json")
    kw.setdefault("state_path", state or None)
    kw.setdefault("background", True)
    return Reporter(repo, component, url, token, mode=mode, **kw)


_shared: dict = {}
_shared_mu = threading.Lock()


def shared(component: str):
    """One reporter per component for the process, from the environment (None when off)."""
    with _shared_mu:
        if component not in _shared:
            _shared[component] = from_env(component)
        return _shared[component]


# --------------------------------------------------------------------------- callers' helpers
# One safe entry point per kind of fault, so each place that sees a fault is one line.  None of these raises.

_NEVER_TEXT = re.compile(r"(?i)unreachable|timed out|timeout|status 5\d\d|no space|disk full|connection refused")


def report(component: str, error_class: str, signal: str, label: str = "", *, fn: str | None = None) -> bool:
    """Count one fault of ``component`` (a fixed ``label`` word, never data) on its shared reporter."""
    try:
        rep = shared(component)
        return bool(rep is not None and rep.note(error_class, signal, _Label(label or signal), fn=fn))
    except Exception:  # noqa: BLE001
        return False


def report_exception(component: str, exc: BaseException, *, fn: str | None = None, signal: str | None = None) -> bool:
    """A handler of ``component`` raised: counted by exception class only."""
    try:
        rep = shared(component)
        return bool(rep is not None and rep.note_exception(exc, fn=fn, signal=signal))
    except Exception:  # noqa: BLE001
        return False


def note_plex_fault(exc: BaseException, fn: str | None = None) -> bool:
    """A Plex read failed.  The client words its errors ``HTTP <code>`` (401/403 and 429 need a person, 5xx are
    never reported) and ``failed: <ExceptionName>`` for a transport or JSON error.  Anything else that
    escapes a read (an answer whose shape changed makes the reader raise TypeError, KeyError ...) is a
    code-fixable schema fault."""
    try:
        text = str(exc)
        m = re.search(r"HTTP (\d{3})", text)
        if m:
            c = classify_status(int(m.group(1)))
            return bool(c) and report("plex-api", c[0], c[1], "status " + m.group(1), fn=fn)
        if type(exc).__name__ == "PlexError":
            kind = re.search(r"failed: (\w+)$", text)
            if kind and kind.group(1) in ("ValueError", "JSONDecodeError", "UnicodeDecodeError"):
                # json.load could not read the answer (XML, an HTML login page, junk bytes)
                return report("plex-api", "schema", "answer-not-json", "ValueError", fn=fn)
            return False  # a settings error, a timeout, a lost connection: not ours to report
        c = classify_exception(exc)
        return bool(c) and report("plex-api", "schema", "answer-shape-drift", type(exc).__name__, fn=fn)
    except Exception:  # noqa: BLE001
        return False


# alert kind (as Runner._alert names it) -> (component, signal, error class)
_ALERT_COMPONENT = {
    "demote_failed": ("tiering-move", "demote-failed"),
    "promote_failed": ("tiering-move", "promote-failed"),
    "restore_failed": ("tiering-move", "restore-failed"),
    "promote_worker_died": ("tiering-move", "promote-worker-died"),
    "remote_read_fault": ("tierfs", "remote-read-fault"),
    "bad_chunk": ("tierfs", "bad-chunk"),
    "l_gone_mass": ("tierfs", "library-files-gone-at-once"),
    "tierfs_mount_dead": ("tierfs", "mount-dead"),
}


def note_alert(kind: str, detail: dict | None = None) -> bool:
    """Route an alert the runner raised to the component that owns it.  A move that failed and a tierfs
    fault need a person.  A redownload refused because the arr's item is another title is the title
    match failing its own check (code-fixable).  Full disk and timeouts are never reported."""
    try:
        detail = detail or {}
        reason = str(detail.get("reason") or "")
        if _NEVER_TEXT.search(reason):
            return False
        if kind == "redownload_failed" and reason.startswith("arr item mismatch"):
            return report("title-match", "logic", "arr-item-mismatch", "identity check refused", fn="identity_mismatch")
        hit = _ALERT_COMPONENT.get(kind)
        if hit:
            return report(hit[0], NEEDS_PERSON, hit[1], kind.replace("_", " "))
        return False
    except Exception:  # noqa: BLE001
        return False
