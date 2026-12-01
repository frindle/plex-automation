"""Self-escalation: report a repeated, code-shaped failure to the home lab queue.

When an indexer's answer stops matching what the client reads (not XML any more, or a
feed whose items the client cannot use), the client can only log it and go on.  With
``ESCALATION_QUEUE_URL``, ``ESCALATION_QUEUE_TOKEN`` and ``ESCALATION_REPO`` all set, a
:class:`Reporter` also counts the failure and posts a small report to the queue's
``/api/escalations``, which may turn it into a fix task.  Any of them unset: nothing is
sent.

What leaves the process is safe by construction.  A report holds a fixed signal name, a
count, two calendar days and the *shape* of the answer: tag and attribute names from a
fixed list (anything else is written ``x``), never an attribute value, text, URL, key or
indexer name.  The queue scans each report again and refuses it whole if anything looks
private.

A report is posted when its count reaches 1, 3, 10, 30 or 100, so one bad night costs a
handful of small requests at most.  Nothing here raises: a failed report must never fail
the work that noticed the problem.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import urllib.request
import xml.etree.ElementTree as ET

log = logging.getLogger(__name__)

ROUTE = "/api/escalations"
POST_AT = (1, 3, 10, 30, 100)
MAX_KINDS = 20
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


def fingerprint(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]


class Reporter:
    """Counts failures by signal and shape and posts the ones that are due."""

    def __init__(self, repo: str, component: str, url: str, token: str, *, opener=None,
                 today=lambda: dt.date.today().isoformat(), timeout: float = 5.0):
        self.repo, self.component = repo, component
        self.url, self.token = url.rstrip("/") + ROUTE, token
        self._open = opener or urllib.request.urlopen
        self._today, self._timeout = today, timeout
        self._rows: dict = {}

    def note(self, error_class: str, signal: str, raw: bytes) -> bool:
        """Count one failure.  True when a report was posted and accepted."""
        try:
            shape = shape_of(raw)
            fp = fingerprint(self.component, signal, shape)
            row = self._rows.get(fp)
            if row is None:
                if len(self._rows) >= MAX_KINDS:
                    return False
                row = self._rows[fp] = {"count": 0, "first": self._today()}
            row["count"] += 1
            if row["count"] not in POST_AT:
                return False
            body = {"repo": self.repo, "component": self.component, "error_class": error_class,
                    "signal": signal, "fingerprint": fp, "count": row["count"],
                    "first_day": row["first"], "last_day": self._today(),
                    "fields": {"answer": shape.split("\n", 1)[0][:160]},
                    "fixture": {"name": "%s-%s.txt" % (signal, fp[:8]), "text": shape}}
            req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST", headers={
                "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            with self._open(req, timeout=self._timeout) as res:
                ok = 200 <= res.status < 300
            log.info("escalation: component=%s signal=%s count=%d sent=%s", self.component, signal, row["count"], ok)
            return ok
        except Exception as exc:  # never the caller's problem
            log.info("escalation: component=%s signal=%s not sent (%s)", self.component, signal, type(exc).__name__)
            return False


def from_env(component: str, env=None, **kw) -> Reporter | None:
    """A reporter when the three settings are present, else None (the default: off)."""
    e = os.environ if env is None else env
    url = (e.get("ESCALATION_QUEUE_URL") or "").strip()
    token = (e.get("ESCALATION_QUEUE_TOKEN") or "").strip()
    repo = (e.get("ESCALATION_REPO") or "").strip()
    if not (url and token and repo) or not url.startswith(("http://", "https://")):
        return None
    return Reporter(repo, component, url, token, **kw)
