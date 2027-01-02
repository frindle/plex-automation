"""AltMount clients: NZB import and a WebDAV reader.

Import goes through AltMount's SABnzbd-compatible endpoint (``/sabnzbd/api``),
which authenticates with the API key and takes the NZB as an upload. The
``/import/file`` endpoint is not used: it needs the NZB on AltMount's own disk,
and its ``target_path`` option deletes whatever is at that path. We never use
``target_path`` in any form.

AltMount zero-fills missing segments and still answers 206, so a successful
read proves nothing. ``WebDavReader.sha256_full`` exists so callers can compare
a full-read hash with the local one.

Nothing here logs keys, passwords or URLs. Error messages carry only the HTTP
status and a short reason.

Environment:
  ALTMOUNT_URL         base URL of the AltMount API
  ALTMOUNT_API_KEY     API key (32 characters when set through key_override)
  ALTMOUNT_MOUNT_PATH  optional: AltMount's mount path, stripped from the path
                       it reports so the result is relative to the WebDAV root
  ALTMOUNT_CATEGORY    optional import category
  TIERFS_REMOTE_BASE / TIERFS_REMOTE_USER / TIERFS_REMOTE_PASS  WebDAV
  TIERING_ALTMOUNT_ALLOW_HTTP=1  allow plain http to a host that is not loopback
                       (a trusted LAN only; the key and password are sent in clear).
                       Without it, https is required except to localhost.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import http.client
import json
import logging
import os
import re
import ssl
import threading
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET

MEDIA_EXTS = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".wmv")
CHUNK = 1 << 20
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class ReadStopped(Exception):
    """The runner is stopping: a long read ends at its next block (a deferral, never a verdict)."""


class AltMountError(Exception):
    pass


class AltMountNotFound(AltMountError):
    """The path is not there (AltMount lost it): the only answer that says so; no answer at all says nothing."""


class AltMountAuthError(AltMountError):
    pass


class ImportFailed(AltMountError):
    """AltMount could not import this release. ``reason`` is one word from FAIL_REASONS (never
    AltMount's own message, which carries release names)."""

    def __init__(self, msg: str = "", reason: str = "other"):
        super().__init__(msg)
        self.reason = reason


class ImportTimeout(AltMountError):
    pass


# What AltMount's failed history slot says (``fail_message``), as one word. Every file and
# release name is taken out of the message first (``_own_text``), so a title with
# "connection", "eof" or "password" in it steers nothing. Then archive and content wording is
# matched (the first row of _FAIL_TABLE with a match wins), and only after that AltMount's own
# trouble, and that only in transport phrasing (a connection refused or reset, a dial, an i/o
# timeout, an EOF on a connection): a lone "eof" or "timeout" is not transport. No match is
# "other". Whatever the word, it is AltMount's account and not proof the release is bad: the
# caller decides what it is worth.
FAIL_REASONS = ("passworded", "rar_unreadable", "missing_articles", "no_media", "other")


def _words(*frags):
    return tuple(re.compile(r"\b" + f + r"\b") for f in frags)


_FAIL_TABLE = (
    ("passworded", _words(r"password(?:ed|s)?", r"encrypted", r"encryption")),
    ("rar_unreadable", _words(r"rardecode", r"bad volume", r"iterate rar", r"rar archive", r"unrar",
                              r"7z(?:ip)? archive", r"sevenzip",
                              r"(?:corrupt(?:ed)?|damaged|invalid|bad|broken) (?:archive|rar|volume|header)s?",
                              r"archive (?:is )?(?:corrupt(?:ed)?|damaged|invalid|broken|truncated)")),
    ("missing_articles", _words(r"missing (?:segments?|articles?)", r"article not found",
                                r"segments missing", r"430 no such", r"incomplete",
                                r"not enough segments", r"fast-fail segment check",
                                r"failed validation", r"no data",
                                r"no regular files were successfully processed")),
    ("no_media", _words(r"no media", r"no video", r"no valid files", r"no files", r"no playable")),
)
_TRANSPORT = _words(
    r"connection (?:refused|reset|timed out|timeout|closed|lost|aborted|failed)", r"broken pipe",
    r"dial(?:ing)? (?:tcp|udp|error|failed)", r"(?:read|write) (?:tcp|udp)", r"i/o timeout",
    r"tls handshake", r"deadline exceeded", r"context canceled",
    r"(?:connection|request|operation|read|write|dial|network|server|provider|nntp) (?:timed out|timeout)",
    r"no such host", r"(?:network|host) is (?:unreachable|down)",
    r"(?:server|provider|host)s? (?:is |are )?(?:unreachable|unavailable|down|offline|exhausted)",
    r"temporarily unavailable", r"service unavailable", r"too many connections",
    r"no (?:free |available |idle )?connections? (?:available|left)", r"connection pool",
    r"no (?:usable |healthy |available |working |active )?providers?",
    r"shutting down", r"auth(?:entication)? (?:failed|required|rejected|error)",
) + (re.compile(r"\bdial(?:ing)?:"),
     re.compile(r"^(?=.*\bconn(?:ection)?s?\b)(?=.*\beof\b)", re.S))  # an EOF only on a connection
_QUOTED = re.compile(r'"[^"]*"|`[^`]*`|(?<!\w)\'[^\'\s][^\']*\'(?!\w)')
_PATHY = re.compile(r"(?<!\w)(?:[A-Za-z]:)?[\\/][^\s\"]*|\b[\w.\-]+(?:/[\w.\-]+){2,}")
# a file name: anything ending in an extension (.mkv, .part01.rar, .r00, .001)
_FILEY = re.compile(r"[^\s\"'`:;,]*\.(?:part\d+\.rar|r\d{2,3}|\d{3}|[a-z][a-z0-9]{1,4})\b", re.I)
# a release name: three or more dotted parts (Some.Movie.2020.1080p-GRP)
_DOTTED = re.compile(r"[\w\-\[\]()+&']+(?:\.[\w\-\[\]()+&']+){2,}")
_SUBJECT = re.compile(rb'subject="([^"]*)"')


def nzb_file_names(nzb_bytes: bytes, limit: int = 500) -> list[str]:
    """The quoted file names in an NZB's subjects ("Some.Release.part01.rar"), at most
    ``limit``: names to take out of AltMount's message about it."""
    out = []
    for m in _SUBJECT.finditer(nzb_bytes or b""):
        subj = m.group(1).decode("utf-8", "replace").replace("&quot;", '"').replace("&amp;", "&")
        q = re.search(r'"([^"]+)"', subj)
        if q and len(q.group(1)) >= 5:
            out.append(q.group(1))
            if len(out) >= limit:
                break
    return out


def _own_text(message, names=()) -> str:
    """AltMount's own wording: the given names (longest first), anything quoted, anything
    path-like and anything named like a file or a release removed."""
    m = str(message or "")
    for nm in sorted({str(n) for n in names if n and len(str(n)) >= 3}, key=len, reverse=True):
        m = re.sub(re.escape(nm), " ", m, flags=re.I)
    m = _PATHY.sub(" ", _QUOTED.sub(" ", m))
    return _DOTTED.sub(" ", _FILEY.sub(" ", m)).lower()


def classify_fail(message, names=()) -> str | None:
    """One word from FAIL_REASONS for a failed slot's message, or None when the message is
    AltMount's own transport trouble (not the release's doing). ``names`` are the release and
    file names to ignore in the message."""
    m = _own_text(message, names)
    for word, frags in _FAIL_TABLE:
        if any(r.search(m) for r in frags):
            return word
    if any(r.search(m) for r in _TRANSPORT):
        return None
    return "other"


class _Http:
    """Tiny http.client wrapper. Keeps the base URL private."""

    def __init__(self, base: str, timeout: float = 60.0):
        u = urllib.parse.urlsplit(base)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise AltMountError("bad base url")
        if (u.scheme == "http" and u.hostname not in _LOCAL_HOSTS
                and os.environ.get("TIERING_ALTMOUNT_ALLOW_HTTP", "") not in ("1", "true", "yes")):
            raise AltMountError("plain http is only allowed to localhost")
        self._https = u.scheme == "https"
        self._host = u.hostname
        self._port = u.port or (443 if self._https else 80)
        self._prefix = u.path.rstrip("/")
        self._timeout = timeout
        self._ctx = None
        if self._https:
            self._ctx = ssl.create_default_context()
            self._ctx.minimum_version = ssl.TLSVersion.TLSv1_2

    def open(self, method, path, headers=None, body=None):
        if self._https:
            conn = http.client.HTTPSConnection(self._host, self._port, timeout=self._timeout,
                                               context=self._ctx)
        else:
            conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        try:
            conn.request(method, self._prefix + path, body=body, headers=headers or {})
            return conn, conn.getresponse()
        except (OSError, http.client.HTTPException) as e:
            conn.close()
            raise AltMountError(f"request failed: {type(e).__name__}") from None


def _quote_path(p: str) -> str:
    if not p.startswith("/"):
        p = "/" + p
    return urllib.parse.quote(p, safe="/")


# ---------------------------------------------------------------- WebDAV

class WebDavReader:
    """RemoteReader over WebDAV. ``remote_path`` is relative to the WebDAV base."""

    def __init__(self, base: str | None = None, user: str | None = None,
                 password: str | None = None, timeout: float = 60.0):
        base = base if base is not None else os.environ.get("TIERFS_REMOTE_BASE", "")
        user = user if user is not None else os.environ.get("TIERFS_REMOTE_USER", "")
        password = password if password is not None else os.environ.get("TIERFS_REMOTE_PASS", "")
        if not base:
            raise AltMountError("TIERFS_REMOTE_BASE is not set")
        self._http = _Http(base, timeout)
        self._auth = None
        if user or password:
            tok = base64.b64encode(f"{user}:{password}".encode()).decode()
            self._auth = "Basic " + tok

    def _headers(self, extra=None):
        h = dict(extra or {})
        if self._auth:
            h["Authorization"] = self._auth
        return h

    def _check(self, resp, ok=(200, 206, 207)):
        if resp.status == 404:
            raise AltMountNotFound("webdav status 404")
        if resp.status in (401, 403):
            raise AltMountAuthError(f"webdav auth refused ({resp.status})")
        if resp.status not in ok:
            raise AltMountError(f"webdav status {resp.status}")

    def read_range(self, remote_path: str, offset: int, length: int) -> bytes:
        if length <= 0:
            return b""
        rng = f"bytes={offset}-{offset + length - 1}"
        conn, resp = self._http.open("GET", _quote_path(remote_path),
                                     self._headers({"Range": rng}))
        try:
            if resp.status == 416:
                return b""
            self._check(resp, ok=(206,))
            data = resp.read()
        except (OSError, http.client.HTTPException) as e:
            raise AltMountError(f"read failed: {type(e).__name__}") from None
        finally:
            conn.close()
        if len(data) > length:
            raise AltMountError("server returned more than requested")
        return data

    def size(self, remote_path: str) -> int:
        conn, resp = self._http.open("HEAD", _quote_path(remote_path), self._headers())
        try:
            self._check(resp, ok=(200,))
            n = resp.getheader("Content-Length")
            if n is None:
                raise AltMountError("no content length")
            try:
                return int(n)
            except ValueError:
                raise AltMountError("bad content length") from None
        except (OSError, http.client.HTTPException) as e:
            raise AltMountError(f"read failed: {type(e).__name__}") from None
        finally:
            conn.close()

    def sha256_full(self, remote_path: str, stop=None) -> str:
        """Stream the whole file and return its SHA-256 hex digest. `stop()` true: ReadStopped."""
        conn, resp = self._http.open("GET", _quote_path(remote_path), self._headers())
        h = hashlib.sha256()
        got = 0
        try:
            self._check(resp, ok=(200,))
            want = resp.getheader("Content-Length")
            while True:
                if stop is not None and stop():
                    raise ReadStopped()
                b = resp.read(CHUNK)
                if not b:
                    break
                h.update(b)
                got += len(b)
        except (OSError, http.client.HTTPException) as e:
            raise AltMountError(f"read failed: {type(e).__name__}") from None
        finally:
            conn.close()
        if want is not None and got != int(want):
            raise AltMountError("short read")
        return h.hexdigest()

    def listdir(self, remote_dir: str) -> list[dict]:
        """PROPFIND depth 1. Returns [{name, path, size, is_dir}]."""
        body = (b'<?xml version="1.0"?><propfind xmlns="DAV:"><prop>'
                b"<getcontentlength/><resourcetype/></prop></propfind>")
        d = remote_dir if remote_dir.endswith("/") else remote_dir + "/"
        conn, resp = self._http.open(
            "PROPFIND", _quote_path(d),
            self._headers({"Depth": "1", "Content-Type": "application/xml"}), body)
        try:
            self._check(resp, ok=(207,))
            raw = resp.read()
        except (OSError, http.client.HTTPException) as e:
            raise AltMountError(f"read failed: {type(e).__name__}") from None
        finally:
            conn.close()
        ns = {"d": "DAV:"}
        out = []
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            raise AltMountError("bad webdav listing") from None
        for r in root.findall("d:response", ns):
            href = urllib.parse.unquote(r.findtext("d:href", "", ns))
            href = urllib.parse.urlsplit(href).path
            is_dir = r.find(".//d:resourcetype/d:collection", ns) is not None
            ln = r.findtext(".//d:getcontentlength", "0", ns) or "0"
            name = href.rstrip("/").rsplit("/", 1)[-1]
            if is_dir and href.rstrip("/").endswith(d.rstrip("/")):
                continue  # the directory itself
            try:
                size = int(ln)
            except ValueError:
                raise AltMountError("bad content length in listing") from None
            out.append({"name": name, "path": d + name, "size": size, "is_dir": is_dir})
        return out

    def find_media(self, remote_path: str, want_size: int | None = None) -> str:
        """If ``remote_path`` is a directory, return its largest media file, or the one media
        file of ``want_size`` bytes when there is exactly one (an upload of several media
        files: the caller wants the one it holds)."""
        if remote_path.lower().endswith(MEDIA_EXTS):
            return remote_path
        files = [e for e in self.listdir(remote_path)
                 if not e["is_dir"] and e["name"].lower().endswith(MEDIA_EXTS)]
        if not files:
            raise ImportFailed("no media file in imported folder", "no_media")
        same = [e for e in files if want_size and e["size"] == want_size]
        return (same[0] if len(same) == 1 else max(files, key=lambda e: e["size"]))["path"]


# ---------------------------------------------------------------- import

def _safe_name(name: str) -> str:
    n = re.sub(r"[^A-Za-z0-9._\- ]+", "_", name).strip(" .") or "release"
    return n[:150]


def _refused_key(data: dict) -> None:
    """AltMount answers a wrong API key with a 200 and ``status: false``: that is its
    set-up, not the NZB's fault, so it is an auth error, never a failed import."""
    if "api key" in str(data.get("error") or "").lower():
        raise AltMountAuthError("altmount auth refused (api key)")


POLL_FAILS = 5  # history polls in a row that may fail while an import is waited for


class ImportClient:
    """Import an NZB through AltMount and wait for the WebDAV path."""

    def __init__(self, url: str | None = None, apikey: str | None = None, *,
                 reader: WebDavReader | None = None, mount_path: str | None = None,
                 category: str | None = None, poll_interval: float = 2.0,
                 timeout: float = 1800.0, sleep=time.sleep, clock=time.monotonic,
                 http_timeout: float = 60.0, fix_nzb=None, fixed_dir: str | None = None):
        url = url if url is not None else os.environ.get("ALTMOUNT_URL", "")
        apikey = apikey if apikey is not None else os.environ.get("ALTMOUNT_API_KEY", "")
        if not url or not apikey:
            raise AltMountError("ALTMOUNT_URL and ALTMOUNT_API_KEY must be set")
        self._http = _Http(url, http_timeout)
        self._key = apikey
        self._reader = reader
        self._mount = (mount_path if mount_path is not None
                       else os.environ.get("ALTMOUNT_MOUNT_PATH", "")).rstrip("/")
        self._cat = category if category is not None else os.environ.get("ALTMOUNT_CATEGORY", "")
        self._poll = poll_interval
        self._timeout = timeout
        self._sleep = sleep
        self._clock = clock
        self._fix = fix_nzb  # raw -> (raw, info): the retry of a RAR set AltMount cannot read
        self._fixed_dir = fixed_dir  # the relabelled NZBs kept by the original's hash: the next import starts with them
        self._stop = self._late = None  # see within()
        self._jobs: dict = {}  # path an import returned -> the job id this client made for it
        self._jobs_mu = threading.Lock()

    def job_of(self, remote_path: str):
        """The job id this client used for the import that returned `remote_path`, or None."""
        with self._jobs_mu:
            return self._jobs.get(remote_path)

    def within(self, seconds: float, stop=None, late=None) -> "ImportClient":
        """This client for work that can wait for another night: an import is waited for `seconds` at most, and no longer
        once `stop()`. It goes on in AltMount meanwhile, so `late` (backups.Late) keeps its job id: the same NZB then waits
        for that import and makes no second one."""
        c = copy.copy(self)
        c._timeout, c._stop, c._late = seconds, stop, late
        return c

    def remove(self, job_id: str) -> bool:
        """Remove one import by the job id this client made, through AltMount's SABnzbd
        history delete (the same endpoint and key as the import). Only a job id this client
        made is accepted (the caller keeps the record of it, so it survives a restart). AltMount
        answers true even for an id it does not know."""
        if not re.fullmatch(r"[0-9a-f]{32}", str(job_id)):
            raise AltMountError("not a job id of ours")
        q = urllib.parse.urlencode({"name": "delete", "value": job_id, "del_files": "1"})
        body = urllib.parse.urlencode({"mode": "history", "output": "json",
                                       "apikey": self._key}).encode()
        conn, resp = self._http.open(
            "POST", f"/sabnzbd/api?{q}",
            {"Content-Type": "application/x-www-form-urlencoded"}, body)
        if not self._json(resp, conn).get("status"):
            raise AltMountError("altmount refused the removal")
        with self._jobs_mu:
            for k in [k for k, v in self._jobs.items() if v == job_id]:
                del self._jobs[k]
        return True

    def _json(self, resp, conn):
        try:
            if resp.status in (401, 403):
                raise AltMountAuthError(f"altmount auth refused ({resp.status})")
            raw = resp.read()
            if resp.status != 200:
                raise AltMountError(f"altmount status {resp.status}")
            return json.loads(raw)
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise AltMountError(f"bad response: {type(e).__name__}") from None
        finally:
            conn.close()

    def _add(self, nzb_bytes: bytes, release_name: str, job_id: str) -> None:
        boundary = uuid.uuid4().hex
        fname = _safe_name(release_name) + ".nzb"
        fields = {"apikey": self._key, "mode": "addfile", "nzbname": job_id}
        if self._cat:
            fields["cat"] = self._cat
        parts = []
        for k, v in fields.items():
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="nzbfile"; '
                      f'filename="{fname}"\r\nContent-Type: application/x-nzb\r\n\r\n').encode())
        parts.append(nzb_bytes)
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        conn, resp = self._http.open(
            "POST", "/sabnzbd/api?output=json",
            {"Content-Type": f"multipart/form-data; boundary={boundary}"}, b"".join(parts))
        data = self._json(resp, conn)
        if not data.get("status"):
            _refused_key(data)
            raise ImportFailed("altmount refused the nzb")
        if job_id not in (data.get("nzo_ids") or []):
            raise ImportFailed("altmount did not echo the job id")

    def _history(self, job_id: str) -> dict | None:
        # The key goes in the body, never in the URL. AltMount reads ``nzo_ids`` from the
        # query string only (``c.Query``); ``mode`` and ``apikey`` it reads from the query
        # or the form, and it ignores ``output``.
        q = urllib.parse.urlencode({"nzo_ids": job_id})
        body = urllib.parse.urlencode({"mode": "history", "output": "json",
                                       "apikey": self._key}).encode()
        conn, resp = self._http.open(
            "POST", f"/sabnzbd/api?{q}",
            {"Content-Type": "application/x-www-form-urlencoded"}, body)
        data = self._json(resp, conn)
        if data.get("status") is False:
            _refused_key(data)
        for s in (data.get("history") or {}).get("slots") or []:
            if s.get("nzo_id") == job_id:
                return s
        return None

    def import_nzb(self, nzb_bytes: bytes, release_name: str, want_size: int | None = None) -> str:
        """Import and wait. Returns the WebDAV path of the media file (the one of
        ``want_size`` bytes among several, else the largest).

        Raises ImportFailed if AltMount marks the job failed, ImportTimeout if
        it is not done in time. The caller keeps its own archive copy of the NZB.
        A RAR set AltMount cannot read ("bad volume number": volume labels that disagree
        with the headers) is imported once more with ``fix_nzb``'s relabelled copy, when
        that changes the NZB; the same articles, so the proof of the bytes is unchanged.
        """
        kept = self._fixed_get(nzb_bytes)
        if kept is not None:  # the set failed before and was put in its headers' order: no failed import first (29 s on 01-02)
            try:
                return self._import_once(kept, release_name, want_size)
            except ImportFailed:
                pass
        try:
            return self._import_once(nzb_bytes, release_name, want_size)
        except ImportFailed as e:
            if e.reason != "rar_unreadable" or self._fix is None:
                raise
            try:
                fixed, info = self._fix(nzb_bytes)
            except Exception:  # noqa: BLE001  # best effort: the first failure stands
                raise e from None
            if not info.get("changed"):
                raise
            self._fixed_put(nzb_bytes, fixed)
            logging.getLogger(__name__).info("altmount: RAR volumes put in header order (%s), "
                                             "importing again", info.get("volumes"))
            return self._import_once(fixed, release_name, want_size)

    def _fixed_path(self, raw: bytes):
        return os.path.join(self._fixed_dir, hashlib.sha1(raw).hexdigest() + ".nzb") if self._fixed_dir else None

    def _fixed_get(self, raw: bytes):
        try:
            with open(self._fixed_path(raw) or "", "rb") as f:
                return f.read()
        except OSError:
            return None

    def _fixed_put(self, raw: bytes, fixed: bytes) -> None:
        p = self._fixed_path(raw)
        try:
            if p:
                os.makedirs(self._fixed_dir, exist_ok=True)
                tmp = f"{p}.{threading.get_ident()}.tmp"  # two imports of one release do not share a name
                with open(tmp, "wb") as f:
                    f.write(fixed)
                os.replace(tmp, p)
                for n in os.listdir(self._fixed_dir):  # a month without use: the set is not imported any more
                    q = os.path.join(self._fixed_dir, n)
                    if time.time() - os.path.getmtime(q) > 30 * 86400:
                        os.unlink(q)
        except OSError as e:  # only a head start for the next import
            logging.getLogger(__name__).warning("altmount: the relabelled NZB was not kept (%s)", type(e).__name__)

    def _import_once(self, nzb_bytes: bytes, release_name: str, want_size: int | None = None) -> str:
        late = self._late
        taken = late.job(nzb_bytes) if late else None
        job_id = taken or uuid.uuid4().hex
        if late:
            late.begin(nzb_bytes, job_id)  # before the request: a kill leaves no import that nobody knows
        try:
            if not taken:
                self._add(nzb_bytes, release_name, job_id)
                taken = job_id
            path = self.finish(job_id, (release_name, os.path.splitext(release_name)[0], *nzb_file_names(nzb_bytes)), want_size)
        except AltMountError as e:
            if late and (not taken or isinstance(e, ImportFailed)):  # nothing of it goes on in AltMount
                late.end(nzb_bytes)
            raise
        if late:
            late.end(nzb_bytes)
        return path

    def finish(self, job_id: str, names=(), want_size: int | None = None) -> str:
        """Waits for an import and returns its path, as `import_nzb` says."""
        deadline = self._clock() + self._timeout
        bad = 0
        while True:
            try:
                slot = self._history(job_id)
                bad = 0
            except AltMountAuthError:
                raise
            except AltMountError:
                # the import goes on inside AltMount whatever this poll did: a dropped connection is
                # asked again, and only POLL_FAILS in a row end the wait (AltMount is down)
                bad += 1
                if bad >= POLL_FAILS:
                    raise
                slot = None
            if slot:
                st = (slot.get("status") or "").lower()
                if st == "completed":
                    try:
                        path = self._remote_path(slot, want_size)
                    except ImportFailed:  # no path, no media: no caller gets this job id, no row reads it
                        # (a listing that only failed keeps it: another row's file can be at that path)
                        self._drop_failed(job_id)
                        raise
                    with self._jobs_mu:
                        self._jobs[path] = job_id
                    return path
                if st == "failed":
                    word = classify_fail(slot.get("fail_message"), names)
                    self._drop_failed(job_id)  # else the Failed slot stays in AltMount's history
                    if word is None:
                        raise AltMountError("altmount trouble while importing")
                    raise ImportFailed("altmount import failed", word)
            if self._clock() >= deadline or self._stop is not None and self._stop():
                raise ImportTimeout("altmount import not done in time")
            self._sleep(self._poll)

    def _drop_failed(self, job_id: str) -> None:
        try:
            self.remove(job_id)
        except Exception as e:  # noqa: BLE001  # best effort: the ImportFailed still goes up
            logging.getLogger(__name__).warning(
                "altmount: a failed import could not be removed (%s)", type(e).__name__)

    def _remote_path(self, slot: dict, want_size: int | None = None) -> str:
        p = (slot.get("storage") or slot.get("path") or "").replace("\\", "/")
        if not p:
            raise ImportFailed("altmount reported no path")
        if self._mount and p.startswith(self._mount + "/"):
            p = p[len(self._mount):]
        elif self._mount and p == self._mount:
            p = "/"
        if not p.startswith("/"):
            p = "/" + p
        if self._reader is not None:
            p = self._reader.find_media(p, want_size)
        return p
