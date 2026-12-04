"""Where tiering alerts go: the alerts file plus one outbound POST.

``Runner._alert`` and ``restub._alert`` always append a JSON line to ``TIERING_ALERTS``, but
nothing reads that file, and the Pushover path in ``arr-webhook.py`` has no credentials in
production.  This module is the one documented delivery path, and it works in production
without a new secret: every alert is POSTed as JSON to the arr-webhook that the runner
already requires (``TIERING_API``), at ``/tiering/alert``.  arr-webhook writes it to its
activity log, so it shows in ``/digest`` (the page the operator reviews), and pushes it through
Pushover when ``PUSHOVER_TOKEN`` and ``PUSHOVER_USER`` are ever set there.  That is a page to
look at, not a push, until one of those is provisioned.

Environment:
  TIERING_API                  already required: the arr-webhook URL.  Alerts go to ``$TIERING_API/tiering/alert``.
  TIERING_ALERT_WEBHOOK_URL    optional: POST here instead (Home Assistant, ntfy, any JSON endpoint).  Such a
                               body carries no ``lib_path``/path fields.  A public ntfy topic is world-readable:
                               use a private one.
  TIERING_ALERT_WEBHOOK_TOKEN  optional, sent as ``Authorization: Bearer <token>`` (never followed to a redirect).
Neither set: alerts reach the file and the log only, and the process logs that loudly at start-up and on alerts.

The body is ``{"title", "message", "kind", "id", "detail"}``; ``message`` is a short plain-text line.
Delivery never raises and never blocks the caller: a short thread does the POST.  The thread is not a
daemon, so a short-lived process (restub, --switch-live) waits for it (at most the timeout) before it exits.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.request

log = logging.getLogger(__name__)

URL_VAR = "TIERING_ALERT_WEBHOOK_URL"
API_VAR = "TIERING_API"
API_ROUTE = "/tiering/alert"
PATH_KEYS = ("lib_path", "path", "paths", "stub", "dest")
TOKEN_VAR = "TIERING_ALERT_WEBHOOK_TOKEN"
TIMEOUT_S = 8.0
MAX_VALUE = 300
LOUD_EVERY_S = 3600.0  # the "no channel" error repeats at most this often


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):  # the Bearer header must not follow a redirect to another host
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _clip(v):
    s = v if isinstance(v, (int, float, bool)) or v is None else str(v)
    return s[:MAX_VALUE] if isinstance(s, str) else s


def _type_only(reason) -> str:
    """'FileNotFoundError: [Errno 2] ... /mnt/x' -> 'FileNotFoundError'; free text with no type prefix -> 'error'."""
    head = str(reason).split(":", 1)[0].strip()
    return head if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*(Error|Exception|Exit|Timeout|Warning)", head) else "error"


class Sender:
    def __init__(self, url: str, token: str = "", *, opener=None, timeout: float = TIMEOUT_S,
                 background: bool = True, include_paths: bool = True):
        self.url, self.token = url, token
        self._open = opener or _OPENER.open
        self._timeout, self._background = timeout, background
        self.include_paths = include_paths  # False for an outside endpoint: no library paths leave the host

    def body(self, kind: str, id, detail: dict) -> dict:
        d = {str(k): _clip(v) for k, v in (detail or {}).items()
             if self.include_paths or str(k) not in PATH_KEYS}
        if not self.include_paths and "reason" in d:  # an OSError's text carries the library path and title
            d["reason"] = _type_only(d["reason"])
        why = d.get("reason")
        return {"title": "plex tiering: " + kind, "message": "%s id=%s%s" % (
            kind, id, " (%s)" % why if why else ""), "kind": kind, "id": str(id), "detail": d}

    def _post(self, body: dict) -> bool:
        try:
            headers = {"Content-Type": "application/json"}
            if self.token:
                headers["Authorization"] = "Bearer " + self.token
            req = urllib.request.Request(self.url, data=json.dumps(body, default=str).encode(),
                                         method="POST", headers=headers)
            with self._open(req, timeout=self._timeout) as res:
                ok = 200 <= getattr(res, "status", 200) < 300
            if not ok:
                log.error("alert webhook refused kind=%s", body.get("kind"))
            return ok
        except Exception as exc:  # never the caller's problem
            log.error("alert webhook failed kind=%s (%s)", body.get("kind"), type(exc).__name__)
            return False

    def send(self, kind: str, id, detail: dict | None = None) -> bool:
        """Deliver one alert.  With ``background`` it returns True once queued."""
        try:
            body = self.body(kind, id, detail or {})
            if not self._background:
                return self._post(body)
            threading.Thread(target=self._post, args=(body,), daemon=False, name="alert-post").start()
            return True
        except Exception as exc:
            log.error("alert webhook failed kind=%s (%s)", kind, type(exc).__name__)
            return False


def from_env(env) -> Sender | None:
    url = (env.get(URL_VAR) or "").strip()
    if url:
        if not url.startswith(("http://", "https://")):
            log.error("%s is not an http(s) URL: using %s if set", URL_VAR, API_VAR)
        else:
            return Sender(url, (env.get(TOKEN_VAR) or "").strip(), include_paths=False)
    api = (env.get(API_VAR) or "").strip().rstrip("/")
    if api.startswith(("http://", "https://")):
        return Sender(api + API_ROUTE, "")
    return None


class Channel:
    """The sender plus the loud 'nothing is configured' log, shared by every alert writer."""

    def __init__(self, sender: Sender | None, clock=time.monotonic):
        self.sender, self._clock, self._last_loud = sender, clock, None

    def announce(self) -> None:
        if self.sender is None:
            self._loud(force=True)
        else:
            log.info("alerts are delivered to %s", URL_VAR if not self.sender.include_paths else API_VAR + API_ROUTE)

    def _loud(self, force=False) -> None:
        now = self._clock()
        if force or self._last_loud is None or now - self._last_loud >= LOUD_EVERY_S:
            self._last_loud = now
            log.error("NO ALERT CHANNEL: neither %s nor %s is set, so alerts reach only the alerts file and this log. "
                      "Nobody will be told (see tiering/README.md).", API_VAR, URL_VAR)

    def deliver(self, kind: str, id, detail: dict | None = None) -> bool:
        if self.sender is None:
            self._loud()
            return False
        return self.sender.send(kind, id, detail)


def channel_from_env(env) -> Channel:
    ch = Channel(from_env(env))
    ch.announce()
    return ch
