"""Minimal NNTP client for STAT checks over TLS.

``nntplib`` is gone in Python 3.13, so this speaks the few commands it needs
over ``socket`` and ``ssl``: AUTHINFO USER/PASS, then STAT <message-id>.

STATs are pipelined: a whole batch is written, then the replies are read in
order. Each connection handles one batch at a time and the pool runs
``conns`` connections in parallel, so a week-long run over tens of millions of
segments needs only a few dozen STATs a second.

Provider settings come from the environment, never from the repo:
  NNTP_PRIMARY_HOST / _PORT / _USER / _PASS / _CONNS   (and the same for SECONDARY)
  NNTP_<NAME>_TLS=0 turns TLS off (tests only). It is refused unless the host is
  127.0.0.1 or localhost. TLS is 1.2 or newer.

Errors that mean "could not ask" (login refused, quota, dropped link) raise
``NntpUnavailable`` with a ``kind``. They are never reported as missing
segments.
"""
from __future__ import annotations

import collections
import contextlib
import gzip
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

log = logging.getLogger("tiering.offload")

BACKOFF_S = 1.0  # first retry waits this long, then double
# one of several providers that failed is asked again after this long. A refused login may only be a full
# connection table and a viewer may wait for the answer; one odd reply ("protocol") says nothing about the next.
DOWN_S = {"network": 120.0, "auth": 20.0, "quota": 20.0}
SOFT = ("auth", "quota")  # a provider that cannot be asked at all
_sleep = time.sleep
_LIM = threading.local()


ROUND_LIMIT = "round time limit"  # the detail of the "busy" a round that ran out of time ends with


class Limit:
    """The time one STAT round may take: `floor` seconds, or more for a big one: `rate` articles a second
    of what was asked so far (a round of 115,000 articles needs 96 a second to fit 1200 s)."""

    def __init__(self, floor, rate=None):
        self.t0, self.floor, self.rate, self.n = time.monotonic(), floor, rate, 0

    def at(self) -> float:
        return self.t0 + max(self.floor, self.n / self.rate if self.rate else 0)

    def over(self) -> bool:
        return time.monotonic() >= self.at()


@contextlib.contextmanager
def round_limit(seconds, rate=None):
    """STAT rounds begun by this thread in the block end as "busy" (cannot tell, later) when they
    have run this long: a round has no time of its own, and links shared with other work made one
    take an hour. Proves nothing either way, so no check is loosened. None: no limit."""
    old = getattr(_LIM, "lim", None)
    _LIM.lim = None if seconds is None else Limit(seconds, rate)
    try:
        yield
    finally:
        _LIM.lim = old


class NntpUnavailable(Exception):
    """The provider could not be asked. kind: auth, quota, network, protocol, or busy: cannot tell now (no
    connection free, or another provider that did not answer may have the article; `cause` is then its kind)."""

    cause = ""

    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail


@dataclass(frozen=True)
class ProviderCfg:
    host: str
    port: int = 563
    user: str = ""
    password: str = ""
    conns: int = 8
    tls: bool = True
    cafile: str | None = None
    timeout: float = 30.0
    batch: int = 100

    def __post_init__(self):
        # Without TLS the login goes out in cleartext: only the local machine may do that.
        if not self.tls and self.host not in ("127.0.0.1", "localhost"):
            raise ValueError("NNTP TLS can only be turned off for 127.0.0.1 or localhost")

    def __repr__(self) -> str:  # never show host or credentials
        return f"ProviderCfg(conns={self.conns}, tls={self.tls})"

    @classmethod
    def from_env(cls, name: str, env=None) -> "ProviderCfg | None":
        e = os.environ if env is None else env
        p = f"NNTP_{name.upper()}_"
        host = e.get(p + "HOST", "")
        if not host:
            return None
        return cls(host=host, port=int(e.get(p + "PORT", "563") or 563),
                   user=e.get(p + "USER", ""), password=e.get(p + "PASS", ""),
                   conns=int(e.get(p + "CONNS", "8") or 8),
                   tls=e.get(p + "TLS", "1") not in ("0", "false", "no"),
                   cafile=e.get(p + "CAFILE") or None)


_AUTH_CODES = {"480", "481", "482", "502"}
_QUOTA_CODES = {"400", "403"}


def _fail_for(code: str, what: str) -> NntpUnavailable:
    if code in _AUTH_CODES:
        return NntpUnavailable("auth", f"{what} {code}")
    if code in _QUOTA_CODES:
        return NntpUnavailable("quota", f"{what} {code}")
    return NntpUnavailable("protocol", f"{what} {code}")


class _Conn:
    def __init__(self, cfg: ProviderCfg):
        self.cfg = cfg
        self.sock = None
        self.f = None

    def open(self):
        cfg = self.cfg
        try:
            s = socket.create_connection((cfg.host, cfg.port), cfg.timeout)
            if cfg.tls:
                ctx = ssl.create_default_context(cafile=cfg.cafile)
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                s = ctx.wrap_socket(s, server_hostname=cfg.host)
            s.settimeout(cfg.timeout)
            self.sock = s
            self.f = s.makefile("rb")
            code = self._line()[:3]
            if code not in ("200", "201"):
                raise _fail_for(code, "greeting")
            if cfg.user:
                self._send(f"AUTHINFO USER {cfg.user}")
                code = self._line()[:3]
                if code == "381":
                    self._send(f"AUTHINFO PASS {cfg.password}")
                    code = self._line()[:3]
                if code != "281":
                    raise NntpUnavailable("auth", f"login {code}")
        except NntpUnavailable:
            self.close()
            raise
        except (OSError, ssl.SSLError) as e:
            self.close()
            raise NntpUnavailable("network", type(e).__name__) from None

    def _send(self, line: str):
        self.sock.sendall(line.encode("ascii", "replace") + b"\r\n")

    def _line(self) -> str:
        b = self.f.readline(4096)
        if not b:
            raise ConnectionError("closed")
        return b.decode("ascii", "replace").strip()

    def stat_batch(self, ids: list[str]) -> list[bool]:
        """Return True for each id the server has."""
        out: list[bool | None] = [None] * len(ids)
        cmds = []
        for i, mid in enumerate(ids):
            mid = mid.strip().strip("<>")
            if not mid or any(c in mid for c in " \r\n\t\0"):
                out[i] = False  # cannot be a real message-id
                continue
            cmds.append(i)
        try:
            self.sock.sendall(b"".join(
                f"STAT <{ids[i].strip().strip('<>')}>\r\n".encode("ascii", "replace")
                for i in cmds))
            for i in cmds:
                line = self._line()
                code = line[:3]
                if code == "223":
                    want = ids[i].strip().strip("<>")
                    parts = line.split()  # "223 <n> <message-id> [text]"
                    got = parts[2].strip("<>") if len(parts) > 2 else None
                    if got != want:  # a reply that is not for this id: out of step
                        raise NntpUnavailable("protocol", "stat reply for another id")
                    out[i] = True
                elif code == "430":
                    out[i] = False
                else:
                    raise _fail_for(code, "stat")
        except (OSError, ssl.SSLError, ConnectionError) as e:
            raise NntpUnavailable("network", type(e).__name__) from None
        return [bool(x) for x in out]

    def body(self, mid: str) -> list[bytes] | None:
        """BODY of one article as raw lines (CRLF and dot-stuffing removed), or None when
        the server does not have it."""
        mid = mid.strip().strip("<>")
        if not mid or any(c in mid for c in " \r\n\t\0"):
            return None
        try:
            self._send(f"BODY <{mid}>")
            code = self._line()[:3]
            if code == "430":
                return None
            if code != "222":
                raise _fail_for(code, "body")
            lines = []
            while True:
                b = self.f.readline(1 << 16)
                if not b:
                    raise ConnectionError("closed")
                b = b.rstrip(b"\r\n")
                if b == b".":
                    return lines
                lines.append(b[1:] if b.startswith(b"..") else b)
        except (OSError, ssl.SSLError, ConnectionError) as e:
            raise NntpUnavailable("network", type(e).__name__) from None

    def close(self):
        try:
            if self.sock:
                try:
                    self._send("QUIT")
                except OSError:
                    pass
                self.sock.close()
        except OSError:
            pass
        self.sock = self.f = None


# One budget per provider for every opener in the process (STAT pools, BODY readers, the restore's
# header fix). The provider counts open TCP links, idle ones too, so ``used`` counts both.
# shortcut: per process. A one-shot pass or a lab in a second process has its own budget; production
# runs in one process. Keys (host, port, user, tls) are never logged.
IDLE_MAX_S = 45.0  # providers drop idle links: an older one is closed, never reused
STAT_WAIT_S = 300.0  # a background STAT waits this long for a slot, then gives "busy"
_CV = threading.Condition()


class NoConnection(NntpUnavailable):
    """No slot under the provider's connection limit came free before the deadline. Not a verdict
    on the provider or the articles: callers read it as "cannot tell, try later"."""

    def __init__(self, detail: str = "no provider connection free"):
        super().__init__("busy", detail)


@contextlib.contextmanager
def later():
    """STATs begun by this thread serve later (spares, the nightly check, top-ups, swap-queue checks): an offload's or a
    swap's waits for a link go first, and one link in the background share is always left for this lane."""
    old = getattr(_LIM, "lane", "now")
    _LIM.lane = "later"
    try:
        yield
    finally:
        _LIM.lane = old


def serves_later() -> bool:
    """This thread is inside `later`."""
    return getattr(_LIM, "lane", "now") == "later"


class _Budget:
    def __init__(self):
        self.q = {"now": [], "later": []}  # first come, first served inside a lane: waiting tokens
        self.use = {"now": 0, "later": 0}  # background links in use per lane
        self.lane_of: dict = {}  # id(conn) -> its lane, until given back
        self.used = 0  # open links, idle ones included
        self.nonprio = 0  # background links in use
        self.waitp = 0  # priority takers waiting
        self.idle: list = []  # (conn, factory, time returned), oldest first


_B: dict = {}


def _bkey(cfg: ProviderCfg):
    return (cfg.host, cfg.port, cfg.user, cfg.tls)


def _close_all(conns):
    for c in conns:
        try:
            c.close()
        except Exception:  # noqa: BLE001  # a link that will not close is gone anyway
            pass


def _expire(b: _Budget, now: float) -> list:  # under _CV: idle links too old to trust, still counted
    old = [e[0] for e in b.idle if now - e[2] > IDLE_MAX_S]
    if old:
        b.idle = [e for e in b.idle if now - e[2] <= IDLE_MAX_S]
    return old


def _lane_in(b: _Budget, lane, tok, priority, conn=None):  # under _CV: the taker leaves the line and holds a link
    if priority:
        return
    b.q[lane].remove(tok)
    b.use[lane] += 1
    if conn is not None:
        b.lane_of[id(conn)] = lane


def take(cfg: ProviderCfg, *, priority: bool = False, deadline: float | None = None, factory=None,
         fresh: bool = False, lane: str = "now"):
    """An open link to the provider, within ``cfg.conns`` links in the process. ``deadline`` is a
    time.monotonic() value (default: cfg.timeout from now); a slot that is free is taken even
    past it. Background takers (``priority`` False) keep two links for the player and wait behind
    waiting players. ``fresh``: not an idle link (the last one failed). Raises NoConnection at the
    deadline, or whatever opening the link raises (the slot is given back). Idle links are reused
    only by a taker with the same ``factory`` object (a different callable never reuses them: it
    evicts and reopens). Pair with ``give``."""
    factory = factory or _Conn
    if deadline is None:
        deadline = time.monotonic() + cfg.timeout
    limit = max(1, cfg.conns)
    share = max(1, limit - 2)
    if share == 1:
        lane = "now"  # one link to share: one line for everybody, or the lane order would flip
    close_now: list = []
    waiting = False
    tok = object()
    try:
        with _CV:
            b = _B.setdefault(_bkey(cfg), _Budget())
            if not priority:
                b.q[lane].append(tok)
            while True:
                now = time.monotonic()
                old = _expire(b, now)
                if old:  # closed now, counted until then (as in give): a taker that waits held them open and uncounted
                    _CV.release()
                    try:
                        _close_all(old)
                    finally:
                        _CV.acquire()
                        b.used = max(0, b.used - len(old))
                        _CV.notify_all()
                    continue
                # background: first come first served inside a lane. An offload's lane ("now") leaves one link of
                # the share to the later lane while that waits with none; the later lane, while an offload waits, holds one.
                head = priority or b.q[lane][0] is tok
                turn = priority or (head and (
                    (not b.q["later"] or b.use["later"] >= 1 or b.use["now"] < share - 1) if lane == "now"
                    else (not b.q["now"] or b.use["later"] < 1)))
                if priority or (turn and b.waitp == 0 and b.nonprio < share):
                    pick = None
                    if not fresh:
                        pick = next((e for e in reversed(b.idle) if e[1] is factory), None)
                    if pick:
                        b.idle.remove(pick)
                        b.nonprio += not priority
                        _lane_in(b, lane, tok, priority, pick[0])
                        return pick[0]
                    victim = None
                    if b.used >= limit:  # room only by closing an idle link that could not serve us
                        victim = next((e for e in b.idle if fresh or e[1] is not factory), None)
                        if victim:  # its slot passes to us, still counted: closed before ours opens
                            b.idle.remove(victim)
                            close_now.append(victim[0])
                            b.nonprio += not priority
                            _lane_in(b, lane, tok, priority)
                            break
                    if b.used < limit:
                        b.used += 1
                        b.nonprio += not priority
                        _lane_in(b, lane, tok, priority)
                        break
                left = deadline - now
                if left <= 0:
                    raise NoConnection()
                if priority and not waiting:
                    b.waitp += 1
                    waiting = True
                _CV.wait(min(left, IDLE_MAX_S))
    finally:
        with _CV:
            if tok in b.q[lane]:  # a deadline or an error: leaves the line
                b.q[lane].remove(tok)
            if waiting:
                b.waitp -= 1
            _CV.notify_all()
        _close_all(close_now)
    try:
        c = factory(cfg)
        c.open()
        if not priority:
            with _CV:
                b.lane_of[id(c)] = lane
        return c
    except BaseException:
        with _CV:
            b.used -= 1
            b.nonprio -= not priority
            b.use[lane] -= not priority
            _CV.notify_all()
        raise


def give(cfg: ProviderCfg, conn, *, ok: bool, priority: bool = False, network: bool = False,
         factory=None):
    """A link from ``take`` comes back, once, on every path. ``ok``: it goes idle, stamped now;
    otherwise it is closed. ``network``: it failed on the network, so the other idle links are
    probably dead too and are closed."""
    factory = factory or _Conn
    with _CV:
        b = _B.setdefault(_bkey(cfg), _Budget())
        b.nonprio = max(0, b.nonprio - (not priority))
        if not priority:
            ln = b.lane_of.pop(id(conn), "now")
            b.use[ln] = max(0, b.use[ln] - 1)
        drop = []
        if network:
            drop = [e[0] for e in b.idle]
            b.idle = []
        if ok:
            b.idle.append((conn, factory, time.monotonic()))
        else:
            drop.append(conn)
        if not drop:
            _CV.notify_all()
    if drop:  # the slots stay counted until the links are closed: a new one never opens beside them
        _close_all(drop)
        with _CV:
            b.used = max(0, b.used - len(drop))
            _CV.notify_all()


def reset():
    """Tests: close every link and forget the counts."""
    with _CV:
        conns = [e[0] for b in _B.values() for e in b.idle]
        _B.clear()
        _CV.notify_all()
    _close_all(conns)


class NntpPool:
    """STAT batches over the provider's shared budget (``take``, as a background user)."""

    def __init__(self, cfg: ProviderCfg):
        self.cfg = cfg

    def stat_batch(self, ids: list[str], retries: int = 2, until: Limit | None = None, lane: str = "now") -> list[bool]:
        last: NntpUnavailable | None = None
        fresh = False
        for attempt in range(retries + 1):
            if until is not None and until.over():
                raise NntpUnavailable("busy", ROUND_LIMIT)
            if attempt:  # back off before a retry, holding no link
                _sleep(BACKOFF_S * 2 ** (attempt - 1))
            try:
                wait = time.monotonic() + STAT_WAIT_S
                conn = take(self.cfg, deadline=wait if until is None else min(wait, until.at()), fresh=fresh, lane=lane)
            except NntpUnavailable as e:
                if e.kind != "network":  # busy included: cannot tell, the caller decides
                    raise
                last, fresh = e, True
                continue
            try:
                res = conn.stat_batch(ids)
            except NntpUnavailable as e:
                give(self.cfg, conn, ok=False, network=e.kind == "network")
                if e.kind != "network":
                    raise
                last, fresh = e, True  # the retry opens a link of its own: an idle one may be as stale
                continue
            except BaseException:
                give(self.cfg, conn, ok=False)
                raise
            give(self.cfg, conn, ok=True)
            return res
        raise last or NntpUnavailable("network")

    def has_body(self, mid: str) -> bool:
        """The article's BODY is there (it is read and thrown away), False only for a clear "no such article". STAT alone can
        claim an article the body of which is on no server. Anything else (no free link, a network fault, the round's limit)
        raises NntpUnavailable: that is no verdict. It uses the background lane, never a player's links."""
        until = getattr(_LIM, "lim", None)
        if until is not None and until.over():
            raise NntpUnavailable("busy", ROUND_LIMIT)
        wait = time.monotonic() + STAT_WAIT_S
        conn = take(self.cfg, deadline=wait if until is None else min(wait, until.at()), lane="later")
        try:
            got = conn.body(mid) is not None
        except NntpUnavailable as e:
            give(self.cfg, conn, ok=False, network=e.kind == "network")
            raise
        except BaseException:
            give(self.cfg, conn, ok=False)
            raise
        give(self.cfg, conn, ok=True)
        return got

    def close(self):
        """Nothing of its own to close: idle links belong to the shared budget, which ages them out."""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


# Files an NZB may carry beside the release that nothing reads: AltMount streams the media (or
# the RAR volumes that hold it), never these. Uploads often lack one of their articles on a
# provider (an NFO most of all), so asking for them would fail releases whose media is whole.
SIDE_EXTS = frozenset({"nfo", "sfv", "srr", "txt", "diz", "url", "md5", "nzb", "jpg", "jpeg", "png", "gif"})


def side_file(subject: str | None) -> bool:
    """True when an NZB file's subject names, in quotes as yEnc posts do, a side file
    (``SIDE_EXTS``). The last quoted string is the file's name: a subject may quote the
    release or its NZB first (``"Rel.nzb" [01/45] - "rel.part01.rar" yEnc``). A subject with
    no quoted name (an obfuscated post) is never one."""
    names = re.findall(r'"([^"]+)"', subject or "")
    if not names or "." not in names[-1]:
        return False
    return names[-1].rsplit(".", 1)[1].strip().lower() in SIDE_EXTS


def iter_nzb_ids(path: str, skips=side_file):
    """Yield the message-id of every segment in an NZB (plain or gzipped), except those of
    side files (``skips(subject)``): the articles a reader of the release needs."""
    opener = gzip.open if str(path).endswith(".gz") else open
    skip = False
    with opener(path, "rb") as f:
        for ev, el in ET.iterparse(f, events=("start", "end")):
            tag = el.tag.rsplit("}", 1)[-1]
            if ev == "start":
                if tag == "file":
                    skip = skips(el.get("subject"))
                continue
            if tag == "segment":
                t = (el.text or "").strip()
                if t and not skip:
                    yield t
                el.clear()
            elif tag == "file":
                skip = False
                el.clear()


def check_ids(ids, pool: NntpPool, keep: int | None = 100) -> dict:
    """STAT every id. Returns {total, missing, missing_ids[:keep]}."""
    cfg = pool.cfg
    until = getattr(_LIM, "lim", None)  # read here: the batches run in other threads
    lane = getattr(_LIM, "lane", "now")
    total = missing = 0
    missing_ids: list[str] = []
    window = max(2, cfg.conns * 2)
    pending: collections.deque = collections.deque()

    def drain(block_all=False):
        nonlocal total, missing
        while pending and (block_all or len(pending) >= window):
            fut, batch = pending.popleft()
            res = fut.result()  # raises NntpUnavailable
            total += len(batch)
            for mid, ok in zip(batch, res):
                if not ok:
                    missing += 1
                    if keep is None or len(missing_ids) < keep:
                        missing_ids.append(mid)

    ex = ThreadPoolExecutor(max_workers=max(1, cfg.conns))
    try:
        batch: list[str] = []
        for mid in ids:
            batch.append(mid)
            if len(batch) >= cfg.batch:
                if until is not None:
                    until.n += len(batch)
                pending.append((ex.submit(pool.stat_batch, batch, 2, until, lane), batch))
                batch = []
                drain()
        if batch:
            if until is not None:
                until.n += len(batch)
            pending.append((ex.submit(pool.stat_batch, batch, 2, until, lane), batch))
        drain(block_all=True)
    except BaseException:
        for fut, _ in pending:
            fut.cancel()
        raise
    finally:
        ex.shutdown(wait=True)
    return {"total": total, "missing": missing, "missing_ids": missing_ids}


def check_nzb(nzb_path: str, provider_cfg: ProviderCfg, pool: NntpPool | None = None) -> dict:
    """STAT every segment of an NZB on one provider."""
    own = pool is None
    pool = pool or NntpPool(provider_cfg)
    try:
        return check_ids(iter_nzb_ids(nzb_path), pool)
    finally:
        if own:
            pool.close()


BODY_CAP = 25  # articles one check fetches by BODY (about 20 MB); the rest are read by the next calls
BODY_MAX = 500  # more articles than this that only one provider claims: not a whole copy
BODY_KEEP_S = 35 * 86400.0  # a BODY read stays known until the next 30-day recheck


class Checker:
    """Callable ``checker(nzb_path) -> dict`` that keeps its connections open. Several providers
    count as one: an article is missing only when every one of them says so."""

    def __init__(self, cfg: ProviderCfg, *more: ProviderCfg, body_file: str | None = None):
        self.cfg, self.cfgs = cfg, (cfg, *more)
        self.pools = [NntpPool(c) for c in self.cfgs]
        self.down: dict = {}  # pool -> (asked again from then on, its error): no new login for every file
        self.body_yes = None  # message-id -> when a BODY of it was read (`_body_known`)
        self.body_file = body_file  # where they are kept (None: in memory only)
        self._body_mu = threading.RLock()

    def __call__(self, nzb_path: str, both: bool = False) -> dict:
        return self.check_ids(iter_nzb_ids(nzb_path), both)

    def film(self, nzb_path: str) -> dict:
        """The answer for the film data alone: what only PAR2 lacks is not counted."""
        return self.check_ids(self._film_ids(nzb_path))

    def _film_ids(self, nzb_path):
        from .usenet_read import film_data
        return iter_nzb_ids(nzb_path, lambda s: not film_data(s))

    def whole_on_each(self, nzb_path: str) -> bool:
        """Every film-data article is on every provider, not only on some. NntpUnavailable: one could not be asked."""
        ids = list(self._film_ids(nzb_path))
        return bool(ids) and all(not check_ids(iter(ids), pool)["missing"] for pool in self.pools)

    def _body_known(self) -> dict:
        with self._body_mu:
            if self.body_yes is None:
                try:
                    with open(self.body_file) as f:
                        self.body_yes = {m: float(t) for m, t in json.load(f).items()}
                except (OSError, ValueError, TypeError, AttributeError):
                    self.body_yes = {}
            return self.body_yes

    def _body_keep(self) -> None:
        if not self.body_file:
            return
        with self._body_mu:  # one writer; a copy is dumped (another thread may add meanwhile); what is over 35 days goes
            old = time.time() - BODY_KEEP_S
            for m in [m for m, t in self.body_yes.items() if t < old]:
                del self.body_yes[m]
            copy = dict(self.body_yes)
            tmp = f"{self.body_file}.tmp"
            try:
                with open(tmp, "w") as f:
                    json.dump(copy, f)
                os.replace(tmp, self.body_file)
            except OSError as e:  # only a saving of BODY reads
                log.warning("BODY answers not saved: %s", type(e).__name__)

    def confirm(self, claims) -> tuple[list[str], int]:
        """`claims`: [(pool, ids)] of articles only that provider says it has. Read by BODY, BODY_CAP not yet known a call; a
        yes is kept BODY_KEEP_S (a file, so it survives a restart: the verdict of a big file comes after some nights).
        Returns (those a provider answered "no such article" to, those not read yet). No answer is no verdict: it raises
        NntpUnavailable."""
        known, now, gone, read = self._body_known(), time.time(), [], 0
        todo = [(pool, m) for pool, ids in claims for m in ids if now - known.get(m, 0.0) >= BODY_KEEP_S]
        try:
            for pool, m in todo[:BODY_CAP]:
                if pool.has_body(m):
                    with self._body_mu:
                        known[m] = now
                    read += 1
                else:
                    gone.append(m)
        finally:
            if read:
                self._body_keep()
        return gone, max(0, len(todo) - BODY_CAP)

    def _check_both(self, ids) -> dict:
        """`check_ids(both=True)`, for a copy judged for full offloading: every provider is asked for every id. An article on
        none is missing at once; a provider that does not answer means "later"; one only ONE provider claims is fetched by
        BODY from it (`confirm`), BODY_CAP a call; more than BODY_MAX such: not a whole copy (said in "why")."""
        ids, res, failed, new = list(ids), [], [], {}
        now = time.monotonic()
        away = {p: e for p, (until, e) in list(self.down.items()) if now < until}
        for n, pool in enumerate(self.pools, 1):
            if pool in away:  # one that did not answer lately is not asked for every file again
                failed.append(away[pool])
                continue
            try:
                r = check_ids(iter(ids), pool, keep=None)
            except NntpUnavailable as e:
                failed.append(e)
                if len(self.pools) > 1 and e.kind in DOWN_S:
                    new[pool] = (time.monotonic() + DOWN_S[e.kind], e)
                    log.warning("provider %d of %d could not be asked: %s", n, len(self.pools), e.kind)
                continue
            self.down.pop(pool, None)
            res.append((pool, set(r["missing_ids"]), r["total"]))
        self.down.update(new)
        if not res:
            raise next((e for e in failed if e.kind not in SOFT), failed[0]).with_traceback(None)
        if failed:  # the one that did not answer may have what the others lack, or lack what they claim
            e = NntpUnavailable("busy", f"another provider: {failed[0].kind}")
            e.cause = next((x.kind for x in failed if x.kind != "busy"), "")
            raise e
        left = [m for m in ids if all(m in miss for _, miss, _ in res)]
        if left:
            return {"total": res[0][2], "missing": len(left), "missing_ids": left[:100]}
        sole = {i: [] for i in range(len(res))}
        for m in ids:
            have = [i for i, (_, miss, _) in enumerate(res) if m not in miss]
            if len(have) == 1 and len(res) > 1:
                sole[have[0]].append(m)
        total_sole = sum(len(v) for v in sole.values())
        if total_sole > BODY_MAX:
            why = f"{total_sole} articles only one provider claims"
            log.warning("not a whole copy: %s", why)
            return {"total": res[0][2], "missing": total_sole, "missing_ids": [m for v in sole.values() for m in v][:100], "why": why}
        gone, unread = self.confirm([(res[i][0], v) for i, v in sole.items() if v])
        if not gone and unread:
            raise NntpUnavailable("busy", f"{unread} articles only one provider claims are not read yet")
        return {"total": res[0][2], "missing": len(gone), "missing_ids": gone[:100]}

    def check_ids(self, ids, both: bool = False) -> dict:
        """STAT these message-ids; each provider is asked only for what the ones before it lack (`both`: every provider for
        every id, `_check_both`). What only a provider after the first claims is fetched by BODY from it (`confirm`): a STAT
        can say "have it" of an article no server serves."""
        if both and len(self.pools) > 1:
            return self._check_both(ids)
        left, total, failed, new = list(ids), None, [], {}
        now = time.monotonic()
        away = {p: e for p, (until, e) in list(self.down.items()) if now < until}
        for n, pool in sorted(enumerate(self.pools, 1), key=lambda x: x[1] in away):
            if pool in away and total is not None:  # when no other one answers it is asked after all
                failed.append(away[pool])
                continue
            try:
                r = check_ids(iter(left), pool, keep=None)
            except NntpUnavailable as e:
                failed.append(e)
                if len(self.pools) > 1 and e.kind in DOWN_S:
                    new[pool] = (time.monotonic() + DOWN_S[e.kind], e)
                    log.warning("provider %d of %d could not be asked: %s", n, len(self.pools), e.kind)
                continue
            self.down.pop(pool, None)
            total = r["total"] if total is None else total
            left = r["missing_ids"]
            if not left:
                break
        if total is None:
            # a refused login or a used-up quota lasts, and callers stop asking for the night: said only
            # when it is so for every provider
            raise next((e for e in failed if e.kind not in SOFT), failed[0]).with_traceback(None)
        self.down.update(new)  # left alone for a while only when another one answers
        if left and failed:
            # the one that did not answer may have them: "busy" is every caller's "cannot tell"
            e = NntpUnavailable("busy", f"another provider: {failed[0].kind}")
            e.cause = next((x.kind for x in failed if x.kind != "busy"), "")
            raise e
        return {"total": total, "missing": len(left), "missing_ids": left[:100]}

    def silent(self) -> dict:
        """Ask every provider one thing: {its number: why} of those that do not answer."""
        out = {}
        for n, pool in enumerate(self.pools, 1):
            try:
                check_ids(iter(["are-you-there@localhost"]), pool)
            except NntpUnavailable as e:
                if e.kind != "busy":
                    out[n] = e.kind
        return out

    def close(self):
        for pool in self.pools:
            pool.close()
