"""Where tiering alerts go: the alerts file plus one outbound webhook.

``Runner._alert`` and ``restub._alert`` always append a JSON line to ``TIERING_ALERTS``, but
nothing reads that file, and the Pushover path in ``arr-webhook.py`` has no credentials in
production.  An alert nobody sees is not an alert.  This module is the one documented
delivery path: with ``TIERING_ALERT_WEBHOOK_URL`` set, every alert is also POSTed to it as
JSON (point it at a Home Assistant webhook, an ntfy topic, or any endpoint that takes JSON).

Environment:
  TIERING_ALERT_WEBHOOK_URL    http(s) URL to POST to.  Unset: alerts reach the file and the log only,
                               and the process logs that loudly at start-up and on every alert.
  TIERING_ALERT_WEBHOOK_TOKEN  optional, sent as ``Authorization: Bearer <token>``.

The body is ``{"title", "message", "kind", "id", "detail"}``; ``message`` is a short plain-text line.
Delivery never raises and never blocks the caller (a short daemon thread does the POST).
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request

log = logging.getLogger(__name__)

URL_VAR = "TIERING_ALERT_WEBHOOK_URL"
TOKEN_VAR = "TIERING_ALERT_WEBHOOK_TOKEN"
TIMEOUT_S = 8.0
MAX_VALUE = 300
LOUD_EVERY_S = 3600.0  # the "no channel" error repeats at most this often


def _clip(v):
    s = v if isinstance(v, (int, float, bool)) or v is None else str(v)
    return s[:MAX_VALUE] if isinstance(s, str) else s


class Sender:
    def __init__(self, url: str, token: str = "", *, opener=None, timeout: float = TIMEOUT_S,
                 background: bool = True):
        self.url, self.token = url, token
        self._open = opener or urllib.request.urlopen
        self._timeout, self._background = timeout, background

    def body(self, kind: str, id, detail: dict) -> dict:
        d = {str(k): _clip(v) for k, v in (detail or {}).items()}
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
            threading.Thread(target=self._post, args=(body,), daemon=True).start()
            return True
        except Exception as exc:
            log.error("alert webhook failed kind=%s (%s)", kind, type(exc).__name__)
            return False


def from_env(env) -> Sender | None:
    url = (env.get(URL_VAR) or "").strip()
    if not url.startswith(("http://", "https://")):
        if url:
            log.error("%s is not an http(s) URL: alerts are NOT delivered anywhere", URL_VAR)
        return None
    return Sender(url, (env.get(TOKEN_VAR) or "").strip())


class Channel:
    """The sender plus the loud 'nothing is configured' log, shared by every alert writer."""

    def __init__(self, sender: Sender | None, clock=time.monotonic):
        self.sender, self._clock, self._last_loud = sender, clock, None

    def announce(self) -> None:
        if self.sender is None:
            self._loud(force=True)
        else:
            log.info("alerts are delivered to the webhook in %s", URL_VAR)

    def _loud(self, force=False) -> None:
        now = self._clock()
        if force or self._last_loud is None or now - self._last_loud >= LOUD_EVERY_S:
            self._last_loud = now
            log.error("NO ALERT CHANNEL: %s is not set, so alerts reach only the alerts file and this log. "
                      "Nobody will be told. Set %s (see tiering/README.md).", URL_VAR, URL_VAR)

    def deliver(self, kind: str, id, detail: dict | None = None) -> bool:
        if self.sender is None:
            self._loud()
            return False
        return self.sender.send(kind, id, detail)


def channel_from_env(env) -> Channel:
    ch = Channel(from_env(env))
    ch.announce()
    return ch
