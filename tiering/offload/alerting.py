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
An alert that thread could not deliver (the receiver restarting, a timeout) is offered again by a daemon
thread after each wait in ``RETRY_S``, for as long as the process lives.
"""
from __future__ import annotations

import json
import logging
import re
import sys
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
RETRY_S = (30.0, 120.0, 600.0, 3600.0)  # a background alert nothing took is offered again after each of these
MAX_RETRYING = 50  # alerts waiting for another try at once; one past that has its one try, as before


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
        self._retry = threading.BoundedSemaphore(MAX_RETRYING)

    def body(self, kind: str, id, detail: dict) -> dict:
        ny = (detail or {}).get("needs_you")  # an item for the needs-you page: its own body field, whole
        d = {str(k): _clip(v) for k, v in (detail or {}).items()
             if k != "needs_you" and (self.include_paths or str(k) not in PATH_KEYS)}
        if not self.include_paths and "reason" in d:  # an OSError's text carries the library path and title
            d["reason"] = _type_only(d["reason"])
        why = d.get("reason")
        out = {"title": "plex tiering: " + kind, "message": "%s id=%s%s" % (
            kind, id, " (%s)" % why if why else ""), "kind": kind, "id": str(id), "detail": d}
        if isinstance(ny, dict) and self.include_paths:  # the page lives on the arr-webhook, not on a custom endpoint
            out["needs_you"] = ny
        return out

    def _post(self, body: dict) -> bool:
        return self._post_read(body)[0]

    def _post_keep(self, body: dict) -> None:
        """The background post.  A refusal or a network error is not the end of the alert: a daemon thread
        (a process about to exit is not held) offers it again.  An alert the receiver took but answered
        too late arrives twice, which beats not at all."""
        # shortcut: the alerts waiting are in memory, so a restart loses them; keep them in the state db
        # and send them from the runner's pass when one lost that way matters
        if self._post(body) or not self._retry.acquire(blocking=False):
            return
        try:
            threading.Thread(target=self._again, args=(body,), daemon=True, name="alert-retry").start()
        except Exception:  # no thread to be had: the alert had its one try
            self._retry.release()

    def _again(self, body: dict) -> None:
        try:
            for wait in RETRY_S:
                time.sleep(wait)
                if self._post(body):
                    log.info("alert delivered late kind=%s", body.get("kind"))
                    return
            log.error("alert not delivered kind=%s: given up after %d more tries", body.get("kind"), len(RETRY_S))
        finally:
            self._retry.release()

    def _post_read(self, body: dict):
        """(accepted, the answer's JSON object or {}).  Never raises."""
        try:
            headers = {"Content-Type": "application/json"}
            if self.token:
                headers["Authorization"] = "Bearer " + self.token
            req = urllib.request.Request(self.url, data=json.dumps(body, default=str).encode(),
                                         method="POST", headers=headers)
            answer = {}
            with self._open(req, timeout=self._timeout) as res:
                ok = 200 <= getattr(res, "status", 200) < 300
                if ok:
                    try:
                        got = json.loads(res.read() or b"{}")
                        answer = got if isinstance(got, dict) else {}
                    except Exception:  # an endpoint that answers no JSON: accepted, nothing more known
                        answer = {}
            if not ok:
                log.error("alert webhook refused kind=%s", body.get("kind"))
            return ok, answer
        except Exception as exc:  # never the caller's problem
            log.error("alert webhook failed kind=%s (%s)", body.get("kind"), type(exc).__name__)
            return False, {}

    def send_test(self):
        """One test alert, now, down the same path real alerts take.  Returns "push" when a push channel took
        it (a custom webhook that answered 2xx, or the arr-webhook saying it pushed), "digest" when it only
        reached the digest page, "failed" when nothing took it."""
        ok, answer = self._post_read(self.body("alert_test", "test", {"reason": "test alert, ignore"}))
        if not ok:
            return "failed"
        if not self.include_paths:
            return "push"  # TIERING_ALERT_WEBHOOK_URL: an endpoint chosen to reach a person
        return "push" if answer.get("pushed") is True else "digest"

    def send(self, kind: str, id, detail: dict | None = None) -> bool:
        """Deliver one alert.  With ``background`` it returns True once queued."""
        try:
            body = self.body(kind, id, detail or {})
            if not self._background:
                return self._post(body)
            threading.Thread(target=self._post_keep, args=(body,), daemon=False, name="alert-post").start()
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


CHANNEL_ROUTE = "/tiering/alert-channel"


def reach(env, opener=None, timeout: float = 3.0) -> str:
    """Can an alert reach a phone?  "push", "digest" (only the digest page), "none" (no channel at all) or
    "unknown" (the arr-webhook did not answer).  The arr-webhook says whether it holds push credentials;
    a custom webhook is an endpoint chosen to reach a person.  Never raises, never returns a credential."""
    try:
        sender = from_env(env)
        if sender is None:
            return "none"
        if not sender.include_paths:
            return "push"
        api = (env.get(API_VAR) or "").strip().rstrip("/")
        req = urllib.request.Request(api + CHANNEL_ROUTE, method="GET")
        with (opener or _OPENER.open)(req, timeout=timeout) as res:
            got = json.loads(res.read() or b"{}")
        if not isinstance(got, dict) or "push" not in got:
            return "unknown"
        return "push" if got["push"] is True else "digest"
    except Exception:  # noqa: BLE001
        return "unknown"


_REACH_LINE = {
    "push": "alerts can reach a phone (push credentials are present)",
    "digest": "alerts reach only the digest page: no push credentials, nobody is pushed",
    "none": "alerts reach only the alerts file and this log: no channel is set",
    "unknown": "cannot tell whether alerts reach a phone: the alert endpoint did not answer",
}


def log_reach(env, opener=None) -> str:
    """One line at start saying where alerts can go."""
    r = reach(env, opener)
    (log.info if r == "push" else log.warning)("alert reach: %s", _REACH_LINE[r])
    return r


def main(argv=None, env=None, opener=None) -> int:
    """``python -m offload.alerting --test``: send one test alert down the real path.  Exit 0 when a push
    channel took it, 1 when it reached only the digest page or nothing, 2 on a bad command line."""
    import os
    args = sys.argv[1:] if argv is None else list(argv)
    if args != ["--test"]:
        print("usage: python -m offload.alerting --test", file=sys.stderr)
        return 2
    e = os.environ if env is None else env
    sender = from_env(e)
    if sender is None:
        print("alert test: no channel is set (%s or %s); nothing was sent" % (API_VAR, URL_VAR))
        return 1
    if opener is not None:
        sender._open = opener
    sender._background = False
    outcome = sender.send_test()
    print("alert test: %s" % {"push": "a push channel took it", "digest": "reached only the digest page; no push",
                              "failed": "nothing took it"}[outcome])
    return 0 if outcome == "push" else 1


if __name__ == "__main__":
    sys.exit(main())
