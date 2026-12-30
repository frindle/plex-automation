"""End-to-end scenarios for the Plex Usenet offload, driven through a real Plex player.

Runs INSIDE the tiering container (it has the state DB, the events file and the server token in
its environment; the token is never printed and never leaves the container):

    docker exec -i tiering python3 -I - <scenario> [...] < plex_e2e.py

The player is a headless plex-mpv-shim in claude-sandbox (tests/e2e/player). The server learns of
it through GDM and then proxies remote-control commands to it, exactly as it does for a phone.

Output: lines `PASS|FAIL|SKIP|INFO <scenario> <text>` carry counts and states only. Lines that
start with `DETAIL ` hold ids and are sent to syslog by the job, never to the runner log.

Scenarios: up, AB (A + B), I, stop, C, state; the live substitute (the release cannot be fetched, the
next best copy takes its place and the viewer does not notice): D (the play waits), G (nothing
qualifies), E (the planned alternative), F (a live search), H (a paused player), N (the new row is a
normal row), fail and unfail (steps for a job); and the other ways Plex and the arrs use a
file: T (server transcode), L (a lost stretch rebuilt live while a transcode plays through it), S (seek past the head and back), Z (long pause, resume), M (two streams at
once), P (Plex's own analysis and scan), R (arr refresh and rescan), K (audio and subtitle tracks),
W (demotes hold while a watched file is fetched), audit (nothing left dangling).
One run at a time (a lock beside the pending-undo file; a second run exits 4). Every run first replays the undos a
killed run left; `pending-undo` lists them, `discard-undo <key>...` drops them unreplayed (see parity.py).
Environment: PLEX_URL, PLEX_TOKEN (container), TIERING_DB, TIERFS_EVENTS, TIERING_ALERTS (container);
E2E_SERVER_URL (the server address the PLAYER can reach), E2E_PLAYER_ID, E2E_SUBSTITUTE=1 (the
substitute PR is deployed; D to H and N skip without it), E2E_SWAP_BUDGET_S (longest time a switch may
take before the picture moves again, default 900: the wait tierfs gives a read), E2E_GAP_S (longest
time the server may list no session during a switch, default 45), E2E_SUB_MAX (substitutes allowed in
20 hours, default 3), E2E_D_WATCH_S (how long D watches the waiting play, default 150), E2E_N_WAIT_S
(how long N waits for the hash build and the promote, default 2400), E2E_WAIT_S (longest wait for bytes that are not
local, default 600), E2E_PAUSE_S (pause length in Z, default 960), E2E_SECOND_MB (bytes the second
stream reads in M, default 64), E2E_SECOND_ROLE (a pick.json role whose row M may read as a second file),
E2E_WINDOW_S (how long W samples the runner, default 120), E2E_ATTACH_S (how long W waits for another
scenario's play of the try row before it starts its own, default 0: set it when W runs beside S).
"""
import array
import bisect
import collections
import contextlib
import hashlib
import http.client
import json
import math
import operator
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

PLAYER = os.environ.get("E2E_PLAYER_ID", "e2e00000-0000-4000-8000-00000000e2e0")
PROVIDER = "com.plexapp.plugins.library"
RESULTS = []
MIB = 1 << 20


def mask_paths(text):
    """`text` with every path-like run replaced, so an OSError's message never puts a media path in the report.
    A quoted run that holds a slash goes whole, up to the LAST quote of its kind on the line that ends a word (a
    name may hold that quote itself, as in "a 'n' b"); an unquoted one goes to the end of its line, since a name
    may hold spaces and nothing tells where it stops (over-masking is the safe side)."""
    t = re.sub(r"(['\"])(?:[A-Za-z]:)?[\\/][^\n]*\1(?=[\s,;:)\].]|$)", "<path>", str(text))
    return re.sub(r"(?:[A-Za-z]:)?/[^\n]*", "<path>", t)


_PIPE = {"broken": False}


def emit(text):
    """Print one line. A closed stdout (the docker exec client was killed) must not stop the run: the cleanups
    after it still have to happen, so the line is dropped and the rest of the run goes on."""
    if _PIPE["broken"]:
        return
    try:
        print(text, flush=True)
    except (BrokenPipeError, OSError, ValueError):
        _PIPE["broken"] = True
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass


class Interrupted(BaseException):
    """A SIGTERM or SIGHUP (the watchdog's kill, a closed terminal) turned into an exception, so the `finally`
    blocks of the running scenario put things back. A BaseException: no `except Exception` swallows it."""


_SIG = {"hit": False}


def _on_signal(signum, frame):
    if _SIG["hit"]:  # the cleanups the first one started must not be cut short by a second
        return
    _SIG["hit"] = True
    raise Interrupted(signal.Signals(signum).name)


def install_signal_handlers():
    """SIGTERM and SIGHUP raise Interrupted in the main thread; SIGPIPE is ignored (a write to a closed pipe
    then raises BrokenPipeError, which `emit` survives). Returns the previous handlers."""
    old = {}
    _SIG["hit"] = False
    for name, h in (("SIGTERM", _on_signal), ("SIGHUP", _on_signal), ("SIGPIPE", signal.SIG_IGN)):
        sig = getattr(signal, name, None)
        if sig is not None:
            old[sig] = signal.signal(sig, h)
    return old


def tierfs_healthy():
    """True when tierfs answers on its /healthz: the runner's own probe (offload.notify.tierfs_healthy), else
    the same GET here. Never raises; any doubt is False (a scan or an arr rescan is never run on a doubt: links
    that dangle make Plex mark items unavailable)."""
    try:
        mods = _offload_mods()
        if mods:
            from offload import notify
            return bool(notify.tierfs_healthy())
        spec = os.environ.get("TIERFS_HTTP") or "127.0.0.1:9109"
        host, _, port = spec.rpartition(":")
        if host in ("", "0.0.0.0", "::", "[::]"):
            host = "127.0.0.1"
        with urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def tierfs_metrics():
    """{series: value} of tierfs's /metrics (series as written, labels included); {} when it does not answer."""
    spec = os.environ.get("TIERFS_HTTP") or "127.0.0.1:9109"
    host, _, port = spec.rpartition(":")
    if host in ("", "0.0.0.0", "::", "[::]"):
        host = "127.0.0.1"
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/metrics", timeout=5) as r:
            body = r.read().decode("utf-8", "replace")
    except Exception:
        return {}
    out = {}
    for ln in body.splitlines():
        k, _, v = ln.rpartition(" ")
        if k and not ln.startswith("#"):
            try:
                out[k] = float(v)
            except ValueError:
                pass
    return out


def waits_over(m, bound):
    """How many player reads in metrics `m` waited longer than the smallest wait bucket at or above `bound`
    seconds, and that bucket; (None, None) when tierfs gave no wait histogram."""
    pre = 'tierfs_wait_seconds_bucket{le="'
    les = sorted(float(k[len(pre):-2]) for k in m if k.startswith(pre) and not k.endswith('+Inf"}'))
    le = next((b for b in les if b >= bound), None)
    total = m.get(pre + '+Inf"}')
    if le is None or total is None:
        return None, None
    return total - m[pre + "%g" % le + '"}'], le


def client_id(role):
    """A client identifier that is the same on every run of this install (one Plex Devices entry per role, not
    one per run): derived from the Plex address and the player id, never random."""
    h = hashlib.sha1((os.environ.get("PLEX_URL", "") + "|" + PLAYER).encode()).hexdigest()[:8]
    return f"e2e-{role}-{h}"


PRE_RUN = None  # set by parity.register: replays the undos a killed run left (see parity.replay_pending)
UNDO_CMDS = {}  # set by parity.register: "pending-undo" lists those undos, "discard-undo <key>..." drops some


def pending_undo_file():
    """Where the undos a killed run left are kept (see parity.journal_read); the run lock sits beside it."""
    return os.environ.get("E2E_PENDING_UNDO_FILE") or "/state/sync-test/e2e-pending-undo.json"


def pending_undo_count():
    """How many undo records an earlier run left: 0 when there is no file, None when it is there and unreadable."""
    try:
        with open(pending_undo_file()) as f:
            d = json.load(f)
    except FileNotFoundError:
        return 0
    except (OSError, ValueError):
        return None
    return len(d) if isinstance(d, list) else None


_LOCK = {"fd": None}


def take_run_lock():
    """Take the run lock, an exclusive flock on `<pending-undo file>.lock` held until the run ends: one run at a
    time replays undos, makes changes or writes undo records. None when it is held; "busy" when another run holds it
    (or the lock cannot be taken); "unavailable" when the lock file cannot be opened at all. The file is opened
    read-only (a flock needs no write access), so a lock file that another user made, and that this one cannot
    write, still locks. Without the lock no undo record is written, replayed or dropped (see run_lock_held), so a
    run that goes on without it makes no change that needs one."""
    try:
        import fcntl
    except ImportError:
        return "unavailable"
    path, opened = pending_undo_file() + ".lock", False
    # read-only first (made when missing; then as it is, for a folder that cannot be written); for writing only
    # where the file system locks no file that is opened read-only
    for flags in (os.O_RDONLY | os.O_CREAT, os.O_RDONLY, os.O_RDWR):
        try:
            fd = os.open(path, flags, 0o644)
        except OSError:
            continue
        opened = True
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return "busy"
        except OSError:
            os.close(fd)
            continue
        _LOCK["fd"] = fd
        return None
    return "busy" if opened else "unavailable"


def run_lock_held():
    """Does this process hold the run lock? The pending-undo file is written only while it does."""
    return _LOCK["fd"] is not None


def release_run_lock():
    fd, _LOCK["fd"] = _LOCK["fd"], None
    if fd is not None:
        os.close(fd)


def say(kind, scn, text):
    emit(f"{kind} {scn} {text}")
    if kind in ("PASS", "FAIL", "SKIP"):
        RESULTS.append((kind, scn))


def detail(text):
    emit(f"DETAIL {text}")


def check(scn, ok, text):
    say("PASS" if ok else "FAIL", scn, text)
    return ok


class Plex:
    def __init__(self):
        self.base = os.environ.get("PLEX_URL", "").rstrip("/")
        self.token = os.environ.get("PLEX_TOKEN", "")
        if not self.base or not self.token:
            raise SystemExit("PLEX_URL and PLEX_TOKEN must be set")
        self.cmd = int(time.time()) % 100000

    def call(self, method, path, params=None, target=None, timeout=20):
        """(status, parsed JSON or None). Never raises on HTTP errors; the token is a header."""
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        h = {"Accept": "application/json", "X-Plex-Token": self.token,
             "X-Plex-Client-Identifier": "e2e-harness"}
        if target:
            h["X-Plex-Target-Client-Identifier"] = target
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method=method, headers=h),
                                        timeout=timeout) as r:
                body = r.read(8 << 20)
                st = r.status
        except urllib.error.HTTPError as e:
            return e.code, None
        except (urllib.error.URLError, OSError):
            return 0, None
        try:
            return st, (json.loads(body) if body else None)
        except ValueError:
            return st, None

    def raw(self, path, params=None, extra=None, timeout=60, limit=64 << 20):
        """(status, body bytes) of a GET; for playlists and media segments. Never raises."""
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        h = {"X-Plex-Token": self.token, "X-Plex-Client-Identifier": "e2e-harness"}
        h.update(extra or {})
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
                return r.status, r.read(limit)
        except urllib.error.HTTPError as e:
            return e.code, b""
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            return 0, b""

    def mc(self, path, params=None):
        st, doc = self.call("GET", path, params)
        return ((doc or {}).get("MediaContainer") or {}) if st == 200 else {}

    def next_cmd(self):
        self.cmd += 1
        return self.cmd


def _whole_wait(gave_up):
    """How long a scenario waits for its row to be whole again: E2E_L_WHOLE_S (default 2400 s), but at
    most 120 s once the live rebuild gave up or the bytes never came, as it will not turn whole by itself."""
    w = _int(os.environ.get("E2E_L_WHOLE_S"), 2400)
    return min(w, 120) if gave_up else w


def _test_over(*ids):
    """What the viewers do is over: drop the rows' test-dead and test-hold entries, so that the runner reads the rest
    from the kept local copy (runner._HeldCopy), not from Usenet. A promote under way keeps its lost stretch."""
    for p in (os.environ.get("TIERING_TEST_DEAD_FILE") or "/state/test-dead.json",
              os.environ.get("TIERING_TEST_HOLD_FILE") or "/state/test-hold.json"):
        try:
            with open(p) as f:
                cur = json.load(f)
            left = {k: v for k, v in cur.items() if k not in ids}
            if left != cur:
                with open(p + ".tmp", "w") as f:
                    json.dump(left, f)
                os.replace(p + ".tmp", p)
        except (OSError, ValueError, AttributeError):
            pass


def _int(v, d=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return d


# ---- state ----------------------------------------------------------------------------------

def dbro():
    db = sqlite3.connect("file:" + os.environ.get("TIERING_DB", "/state/tiering.db") + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def picked_id():
    """The id pick.json names as the try row."""
    try:
        return (json.load(open("/state/sync-test/pick.json")).get("try") or {}).get("id", "")
    except (OSError, ValueError):
        return ""


def row_of(id):
    r = dbro().execute("select * from files where id=?", (id,)).fetchone()
    return dict(r) if r else None


def _substitute_of(id):
    """The id of the row a substitute put in the place of `id`, or ""."""
    for (d,) in dbro().execute("select detail from events where id=? and kind='restore_done' order by seq desc", (id,)):
        try:
            nid = str((json.loads(d) or {}).get("substitute") or "")
        except (ValueError, AttributeError):
            nid = ""
        if nid:
            return nid
    return ""


def try_chain():
    """The try row's ids, oldest first: the one pick.json names, then each row a substitute put
    in its place (a substitute retires the row and makes a new one for the same library file)."""
    out = [picked_id()]
    while out[-1] and len(out) < 20:
        nid = _substitute_of(out[-1])
        if not nid or nid in out or not row_of(nid):
            break
        out.append(nid)
    return out


def try_id():
    """The try row as it is now: the last row of the chain."""
    return try_chain()[-1]


def events_of(id, since_ts):
    """[(kind, detail)] of the row's events since `since_ts`, oldest first."""
    out = []
    for k, d in dbro().execute("select kind, detail from events where id=? and ts>=? order by seq", (id, since_ts)):
        try:
            j = json.loads(d) if d else {}
        except ValueError:
            j = {}
        out.append((k, j if isinstance(j, dict) else {}))
    return out


def manifest_of(id):
    """The row's tierfs manifest, or None."""
    d = os.environ.get("TIERFS_MANIFESTS", "")
    if not d or not id:
        return None
    try:
        with open(os.path.join(d, f"{id}.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def event_kinds(id, since_ts):
    return [r[0] for r in dbro().execute(
        "select kind from events where id=? and ts>=? order by seq", (id, since_ts))]


def tail_events(since_size, id):
    """tierfs events for `id` written after the file was `since_size` bytes: {kind: count}."""
    p = os.environ.get("TIERFS_EVENTS", "")
    out = {}
    if not p or not os.path.exists(p):
        return None
    with open(p, "rb") as f:
        f.seek(min(since_size, os.path.getsize(p)))
        for ln in f.read().decode("utf-8", "replace").splitlines():
            try:
                j = json.loads(ln)
            except ValueError:
                continue
            if j.get("id") == id:
                out[j.get("ev")] = out.get(j.get("ev"), 0) + 1
    return out


def events_size():
    p = os.environ.get("TIERFS_EVENTS", "")
    return os.path.getsize(p) if p and os.path.exists(p) else 0


def alerts_since(ts):
    """The lines the runner wrote to the owner's alerts file since `ts` (each has kind and id)."""
    p = os.environ.get("TIERING_ALERTS", "")
    out = []
    if not p or not os.path.exists(p):
        return out
    with open(p, "rb") as f:
        f.seek(max(0, os.path.getsize(p) - 2_000_000))
        for ln in f.read().decode("utf-8", "replace").splitlines():
            try:
                j = json.loads(ln)
                t = float(j.get("ts") or 0)
            except (ValueError, TypeError, AttributeError):
                continue
            if t >= ts:
                out.append(j)
    return out


def alert_kinds_since(ts, id=None):
    """{kind: count} of the alerts since ts; with id, only that row's (two scenarios share one run: f5 LD + LT)"""
    out = {}
    for j in alerts_since(ts):
        if id and str(j.get("id") or "")[:8] != id[:8]:
            continue
        k = str(j.get("kind") or j.get("type") or "?")[:30]
        out[k] = out.get(k, 0) + 1
    return out


# ---- player ---------------------------------------------------------------------------------

def player_client(plex):
    for c in plex.mc("/clients").get("Server") or []:
        if c.get("machineIdentifier") == PLAYER:
            return c
    return None


def my_session(plex):
    for m in plex.mc("/status/sessions").get("Metadata") or []:
        if (m.get("Player") or {}).get("machineIdentifier") == PLAYER:
            parts = [p for md in (m.get("Media") or []) for p in (md.get("Part") or [])]
            return {"rk": str(m.get("ratingKey")), "state": (m.get("Player") or {}).get("state") or "",
                    "vo": _int(m.get("viewOffset")), "sizes": [_int(p.get("size")) for p in parts],
                    "files": [p.get("file") for p in parts]}
    return None


def wait_session(plex, rk, timeout, want_state="playing"):
    end = time.time() + timeout
    while time.time() < end:
        s = my_session(plex)
        if s and s["rk"] == str(rk) and (not want_state or s["state"] == want_state):
            return s
        time.sleep(2)
    return None


def play(plex, rk, offset_ms, server_url):
    """playMedia through the server's player proxy, the shape python-plexapi sends (and
    switch_live.py). Returns the HTTP status of the command."""
    mid = plex.mc("/").get("machineIdentifier")
    u = urllib.parse.urlparse(server_url)
    key = f"/library/metadata/{rk}"
    params = {"providerIdentifier": PROVIDER, "machineIdentifier": mid, "protocol": u.scheme,
              "address": u.hostname or "", "port": u.port or (443 if u.scheme == "https" else 80),
              "offset": int(offset_ms), "key": key, "type": "video", "commandID": plex.next_cmd()}
    st, doc = plex.call("POST", "/playQueues", {"type": "video", "uri": f"server://{mid}/{PROVIDER}{key}",
                                                "shuffle": 0, "repeat": 0, "continuous": 0, "own": 1})
    qid = ((doc or {}).get("MediaContainer") or {}).get("playQueueID") if st == 200 else None
    if qid:
        params["containerKey"] = f"/playQueues/{qid}?window=100&own=1"
    st, doc = plex.call("GET", "/security/token", {"type": "delegation", "scope": "all"})
    tok = ((doc or {}).get("MediaContainer") or {}).get("token") if st == 200 else None
    if tok:
        params["token"] = tok
    st, _ = plex.call("GET", "/player/playback/playMedia", params, target=PLAYER, timeout=30)
    return st, bool(qid), bool(tok)


def player_cmd(plex, path, params=None):
    p = {"commandID": plex.next_cmd()}
    p.update(params or {})
    return plex.call("GET", path, p, target=PLAYER, timeout=20)[0]


def advancing(plex, rk, gap=6):
    a = my_session(plex)
    time.sleep(gap)
    b = my_session(plex)
    return a, b, bool(a and b and b["rk"] == str(rk) and b["vo"] > a["vo"])


def switch_check(id):
    """`--switch-live <id> --check` (read-only). Returns (exit code, sessions, ok count, not-ok count)."""
    r = subprocess.run([sys.executable, "-m", "offload.runner", "--switch-live", id, "--check"],
                       capture_output=True, text=True, timeout=120,
                       cwd="/app" if os.path.isdir("/app") else None)
    out = r.stdout + r.stderr
    n = 0
    for ln in out.splitlines():
        if "session(s) playing this row" in ln:
            n = _int(ln.split()[0])
    return r.returncode, n, out.count("remote control OK"), out.count("remote control NOT available"), out


def runner_cmd(args, extra_env=None, timeout=600):
    env = dict(os.environ)
    env.update(extra_env or {})
    r = subprocess.run([sys.executable, "-m", "offload.runner"] + args, capture_output=True, text=True,
                       timeout=timeout, env=env, cwd="/app" if os.path.isdir("/app") else None)
    return r.returncode, r.stdout + r.stderr


def server_url():
    return os.environ.get("E2E_SERVER_URL") or os.environ.get("TIERING_PLEX_PLAYER_URL") \
        or os.environ.get("PLEX_URL", "")


def setup(scn, need_player=True):
    """(plex, id, row) or None after a SKIP/FAIL line."""
    plex = Plex()
    id = try_id()
    if not id:
        say("FAIL", scn, "no try row in pick.json")
        return None
    row = row_of(id)
    if not row:
        say("FAIL", scn, "try row is not in the state DB")
        return None
    if need_player and not player_client(plex):
        say("FAIL", scn, "the sandbox player is not listed in /clients (run job 0350 first)")
        return None
    return plex, id, row


# ---- scenarios ------------------------------------------------------------------------------

def sc_up():
    plex = Plex()
    end = time.time() + 150
    c = None
    while time.time() < end and not c:
        c = player_client(plex)
        if not c:
            time.sleep(5)
    if not c:
        say("FAIL", "up", "the player never appeared in /clients within 150 s (GDM did not reach the server)")
        return
    caps = str(c.get("protocolCapabilities") or "").split(",")
    check("up", "playback" in caps, f"player listed by the server, capabilities: {','.join(sorted(caps))}")
    say("INFO", "up", f"product={c.get('product')} version={c.get('version')}")
    st = player_cmd(plex, "/player/timeline/poll", {"wait": 0})
    check("up", st == 200, f"proxied timeline poll answered HTTP {st}")


def sc_diag():
    """Why does a proxied command fail: the client entry the server holds, and a direct call to the player."""
    plex = Plex()
    c = player_client(plex)
    if not c:
        say("FAIL", "diag", "player not listed")
        return
    say("INFO", "diag", "client entry keys: " + ",".join(sorted(c)))
    addr, port = c.get("address") or c.get("host") or "", c.get("port") or "3000"
    say("INFO", "diag", f"listed port={port} address_is_private={'yes' if str(addr).startswith(('10.', '192.168.', '172.')) else 'no'}")
    for path in ("/player/timeline/poll?wait=0", "/resources"):
        try:
            req = urllib.request.Request(f"http://{addr}:{port}{path}", headers={
                "X-Plex-Client-Identifier": "e2e-harness", "X-Plex-Device-Name": "e2e-harness"})
            with urllib.request.urlopen(req, timeout=10) as r:
                say("INFO", "diag", f"direct GET {path.split('?')[0]} from the server container: HTTP {r.status}")
        except urllib.error.HTTPError as e:
            say("INFO", "diag", f"direct GET {path.split('?')[0]}: HTTP {e.code}")
        except Exception as e:
            say("INFO", "diag", f"direct GET {path.split('?')[0]}: {type(e).__name__}")
    for tgt_path in ("/player/timeline/poll", "/player/playback/pause", "/player/timeline/subscribe"):
        st = player_cmd(plex, tgt_path, {"wait": 0} if "poll" in tgt_path else None)
        say("INFO", "diag", f"proxied {tgt_path}: HTTP {st}")


def sc_state():
    id = try_id()
    row = row_of(id) if id else None
    if not row:
        say("FAIL", "state", "no try row")
        return
    say("INFO", "state", f"try row state={row['state']} size_gb={round((row['size'] or 0) / 1e9, 1)} "
        f"nzb_path={'yes' if row.get('nzb_path') else 'no'} nzb_path2={'yes' if row.get('nzb_path2') else 'no'} "
        f"twin={'yes' if row.get('twin_nzb_path') else 'no'} rating_key={'yes' if row.get('rating_key') else 'no'}")
    man = manifest_of(id)
    say("INFO", "state", f"substitutes that took the try row's place so far: {len(try_chain()) - 1}; "
        f"note={'by hand' if row.get('restore_note') == HAND_NOTE else ('yes' if row.get('restore_note') else 'none')} "
        f"sha256={'yes' if row.get('sha256') else 'no'} "
        f"manifest={'none' if man is None else ('waits for the hash build' if man.get('pending') else 'final')}")
    plex = Plex()
    say("INFO", "state", f"player listed: {'yes' if player_client(plex) else 'no'}; "
        f"sessions on the server: {len(plex.mc('/status/sessions').get('Metadata') or [])}")


def sc_ab():
    """A (play, then switch to the same file at the same offset) with B (--switch-live --check) during the play."""
    s = setup("A")
    if not s:
        return
    plex, id, row = s
    rk = row.get("rating_key")
    if not rk:
        say("FAIL", "A", "the try row has no Plex rating key")
        return
    t0 = time.time()
    state0 = row["state"]
    before_kinds = len(event_kinds(id, 0))
    url = server_url()
    st, queue, tok = play(plex, rk, 60_000, url)
    check("A", st == 200, f"playMedia proxied to the real player: HTTP {st} (play queue {'made' if queue else 'NOT made'}, "
          f"delegation token {'issued' if tok else 'NOT issued'})")
    if st != 200:
        return
    ses = wait_session(plex, rk, 120)
    if not check("A", ses is not None, "a playing session for the try row appeared within 120 s"):
        say("INFO", "A", f"session now: {my_session(plex)}")
        return
    a, b, adv = advancing(plex, rk)
    check("A", adv, f"viewOffset advances while playing ({a['vo'] // 1000}s -> {b['vo'] // 1000}s in 6 s)")
    check("A", abs(b["vo"] - 60_000) < 120_000, f"the 60 s start offset was honoured by the player (offset unit ms): at {b['vo'] // 1000}s")
    size1 = b["sizes"]
    detail(f"A: session part sizes {size1} state before {state0}")

    # B: during the play, read only
    rc, n, ok, bad, out = switch_check(id)
    check("B", rc == 0 and n == 1 and ok == 1 and bad == 0,
          f"--switch-live --check during play: exit {rc}, {n} session(s), remote control OK x{ok}, NOT available x{bad}")
    row2 = row_of(id)
    new_events = [k for k in event_kinds(id, t0) if k.startswith("restore") or k in ("failed", "marked_failed")]
    check("B", not new_events, f"--check changed nothing: no restore or failed events ({len(new_events)} found)")
    detail(f"B: {out[:600]}")

    # A, second half: same file, same offset, through the proxy
    cur = my_session(plex)
    t1 = time.time()
    st, queue, tok = play(plex, rk, cur["vo"], url)
    check("A", st == 200, f"second playMedia (same file, offset {cur['vo'] // 1000}s) accepted: HTTP {st}")
    time.sleep(8)
    ses2 = wait_session(plex, rk, 60)
    ok2 = ses2 is not None
    check("A", ok2, "the session is back on the same item within 60 s of the second playMedia")
    if ok2:
        gap = time.time() - t1
        a2, b2, adv2 = advancing(plex, rk)
        check("A", adv2, f"viewOffset advances after the second playMedia ({a2['vo'] // 1000}s -> {b2['vo'] // 1000}s)")
        lo, hi = cur["vo"] - 5000, cur["vo"] + (time.time() - t1) * 1000 + 30_000
        check("A", lo <= a2["vo"] <= hi, f"the position carried over (within the same scene): {a2['vo'] // 1000}s, "
              f"expected {cur['vo'] // 1000}s plus about {int(gap)}s")
        check("A", b2["sizes"] == size1, "the player is on the same part (same size) after the switch")
    row3 = row_of(id)
    say("INFO", "A", f"row state before {state0}, after {row3['state']}; events added: {len(event_kinds(id, 0)) - before_kinds}")


def sc_i():
    """I: a player that refuses remote control is left alone. The control port was closed by the job."""
    s = setup("I", need_player=False)
    if not s:
        return
    plex, id, row = s
    ses = my_session(plex)
    if not check("I", ses is not None, "the player still has its session (the timeline it sends is outbound)"):
        return
    t0 = time.time()
    a = my_session(plex)
    st_poll = player_cmd(plex, "/player/timeline/poll", {"wait": 0})
    check("I", st_poll != 200, f"a proxied command to the closed control port fails (HTTP {st_poll})")
    st_pm, _, _ = play(plex, ses["rk"], a["vo"], server_url())
    check("I", st_pm != 200, f"a proxied playMedia to it fails, nothing is sent to a player that refuses (HTTP {st_pm})")
    time.sleep(8)
    b = my_session(plex)
    check("I", b is not None and b["rk"] == ses["rk"] and b["vo"] > a["vo"] and b["sizes"] == a["sizes"],
          "the session was left alone: same item, same part, still advancing")
    rc, n, ok, bad, out = switch_check(id)
    say("INFO", "I", f"--check with the control port closed: exit {rc}, {n} session(s), OK x{ok}, NOT available x{bad}")
    if ok:
        say("INFO", "I", "NOTE: --check (and so --switch-live's probe) calls the player controllable from the server's /clients "
            "capabilities alone; it does not test that the control port answers. Real switch would restore first, then fail to send")
    k = [x for x in event_kinds(id, t0) if x.startswith("restore")]
    check("I", not k, f"no restore started ({len(k)} restore events)")
    detail(f"I: {out[:500]}")


def sc_stop():
    plex = Plex()
    st = player_cmd(plex, "/player/playback/stop", {"type": "video"})
    time.sleep(4)
    say("INFO", "stop", f"stop command HTTP {st}; session left: {'yes' if my_session(plex) else 'no'}")


def sc_c():
    """C: the whole file, through the server's part download endpoint (what the Plex app's Download does)."""
    s = setup("C", need_player=False)
    if not s:
        return
    plex, id, row = s
    if row["state"] != "offloaded":
        say("SKIP", "C", f"the try row is {row['state']}, not offloaded (a play or sync makes it whole; re-arm a try row)")
        return
    rk, size, want_sha = row.get("rating_key"), _int(row["size"]), row.get("sha256")
    md = (plex.mc(f"/library/metadata/{rk}").get("Metadata") or [{}])[0]
    part = next((p for m in md.get("Media") or [] for p in m.get("Part") or [] if _int(p.get("size")) == size), None)
    if not check("C", part is not None, "Plex has a part of the manifest's size for the try row"):
        return
    ev0, t0 = events_size(), time.time()
    u = urllib.parse.urlparse(plex.base)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=900)
    conn.request("GET", part["key"] + "?download=1", headers={"X-Plex-Token": plex.token,
                 "X-Plex-Client-Identifier": "e2e-harness-download", "X-Plex-Platform": "Android"})
    r = conn.getresponse()
    check("C", r.status == 200, f"part download answered HTTP {r.status}")
    h, n, last = hashlib.sha256(), 0, time.time()
    while True:
        b = r.read(8 << 20)
        if not b:
            break
        h.update(b)
        n += len(b)
        if time.time() - last > 60:
            say("INFO", "C", f"downloaded {n * 100 // max(size, 1)}%")
            last = time.time()
    conn.close()
    secs = int(time.time() - t0)
    check("C", n == size, f"received {n} of {size} bytes in {secs} s")
    check("C", bool(want_sha) and h.hexdigest() == want_sha, "SHA-256 of the download equals the manifest's (byte-identical)")
    ev = tail_events(ev0, id)
    if ev is None:
        say("INFO", "C", "no tierfs events file visible here; want events not counted")
    else:
        check("C", ev.get("want", 0) >= 1, f"tierfs wrote want events for the file: {ev}")
    end = time.time() + 600
    while time.time() < end and row_of(id)["state"] != "whole":
        time.sleep(10)
    row2 = row_of(id)
    kinds = event_kinds(id, t0)
    check("C", row2["state"] == "whole", f"the row became whole (state {row2['state']})")
    check("C", "promote_start" in kinds and "promoted" in kinds and "failed" not in kinds,
          f"promote ran and finished without a failure (events: {sorted(set(k for k in kinds))})")
    lp = row2.get("lib_path") or ""
    if os.path.exists(lp):
        check("C", os.path.isfile(lp) and not os.path.islink(lp) and os.path.getsize(lp) == size,
              "the library file is a regular file of the original size")
    else:
        say("INFO", "C", "library path is not visible in this container; local file not stat'ed")
    say("INFO", "C", f"alerts during the run: {alert_kinds_since(t0) or 'none'}")


# ---- the live substitute: D, G, E, F, H, N -----------------------------------------------------
#
# What they prove: when the release behind an offloaded file cannot be fetched, the next best copy
# takes its place and the viewer does not notice. Each one makes the release unobtainable the way
# the owner does it (`--mark-failed`: the row is failed, so nothing fetches it), plays the row on
# the real player and then runs the by-hand `--switch-live`, which is the automatic switch's own
# code path. The checks are numbered as in the README: 1 the play goes on, 2 Plex keeps the item,
# 3 the arr keeps its file and grabs nothing, 4 the pick is the same cut, 5 the new row is a
# normal row, 6 only the owner is told, 7 with no candidate nothing changes.
# What they change: the try row only. A swap retires the row and puts a new one (a new id, the
# same library path) in its place: that is the product's result and is not undone. A scenario in
# which no swap happens puts the row back with `--mark-failed --undo`, after stopping the play.

HAND_NOTE = "marked failed by hand"
SWAP_NOTE = "restored from the restore path"


def _sub_common(scn, mode):
    if os.environ.get("E2E_SUBSTITUTE") != "1":
        say("SKIP", scn, "waits for the substitute PR (set E2E_SUBSTITUTE=1 once it is deployed)")
        return None
    s = setup(scn)
    if not s:
        return None
    plex, id, row = s
    held = row["state"] == "failed" and row.get("restore_note") == HAND_NOTE
    if row["state"] != "offloaded" and not held:
        say("SKIP", scn, f"the try row is {row['state']}, not offloaded (offload or re-arm a try row first)")
        return None
    if mode == "E" and not row.get("nzb_path2"):
        say("SKIP", scn, "the try row has no planned alternative (nzb_path2); F covers the live search")
        return None
    if mode == "F" and row.get("nzb_path2"):
        say("SKIP", scn, "the try row has a planned alternative, so no live search would run: run E first (the row it leaves has none)")
        return None
    if mode in ("E", "F", "H"):
        n = dbro().execute("select count(*) from events where kind='substituted' and ts>=?",
                           (time.time() - 20 * 3600,)).fetchone()[0]
        cap = _int(os.environ.get("E2E_SUB_MAX"), 3)
        if n >= cap:
            say("SKIP", scn, f"{n} substitutes in the last 20 hours: the cap of {cap} is reached")
            return None
    return plex, id, row


def _play_near_head_end(plex, row):
    head = _int(row.get("head_len"))
    size = _int(row["size"]) or 1
    dur = _int(((plex.mc(f"/library/metadata/{row['rating_key']}").get("Metadata") or [{}])[0]).get("duration"))
    off = max(int(dur * head / size) - 90_000, 60_000) if dur else 60_000
    st, _, _ = play(plex, row["rating_key"], off, server_url())
    ses = wait_session(plex, row["rating_key"], 120) if st == 200 else None
    return st, ses, off


def _stop_and_wait(plex, timeout=40):
    """Stop the play and wait until the server lists no session of the player."""
    player_cmd(plex, "/player/playback/stop", {"type": "video"})
    end = time.time() + timeout
    while time.time() < end and my_session(plex):
        time.sleep(3)
    time.sleep(5)  # the server closes the file a moment after the session ends
    return my_session(plex) is None


def _mark_failed(scn, id, marker=True):
    """`marker` False: the fill file gets no `failed` line from --mark-failed (the runner's own switch
    holds the row before any marker is written, so a player waits for the switch; --switch-live
    writes the line itself when it leaves the row failed)."""
    row = row_of(id)
    if row["state"] == "failed":
        say("INFO", scn, "the row was already failed by hand when the scenario began")
        return True
    rc, out = runner_cmd(["--mark-failed", id], None if marker else {"TIERFS_MANIFESTS": ""})
    detail(f"{scn}: mark-failed exit {rc}: {out[-300:]}")
    return check(scn, rc == 0 and row_of(id)["state"] == "failed",
                 "the release is made unobtainable: the row is failed by hand (--mark-failed), so nothing fetches it")


def _put_back(scn, plex, id):
    """After a scenario in which no substitute took the row's place: stop the play first (a reader
    that still waits would make the runner fetch the whole file), then undo the mark."""
    cur = row_of(id)
    if not cur or cur["state"] != "failed" or cur.get("restore_note") != HAND_NOTE:
        return
    gone = _stop_and_wait(plex)
    rc, _ = runner_cmd(["--mark-failed", id, "--undo"])
    say("INFO", scn, f"put back: play stopped ({'no session left' if gone else 'a session is still listed'}), "
        f"--mark-failed --undo exit {rc}, row state {row_of(id)['state']}")


def _plex_facts(plex, rk):
    """What Plex holds for the item, from its own analysis of the file."""
    md = _meta(plex, rk, checkFiles=1)
    medias = md.get("Media") or []
    parts = [p for m in medias for p in m.get("Part") or []]
    audio = [s for p in parts for s in p.get("Stream") or [] if _int(s.get("streamType")) == 2]
    m0 = medias[0] if medias else {}
    return {"found": bool(md), "medias": len(medias), "parts": len(parts), "sizes": [_int(p.get("size")) for p in parts],
            "missing": sum(1 for p in parts if p.get("exists") in (False, 0, "0") or p.get("accessible") in (False, 0, "0")),
            "duration": _int(m0.get("duration")), "height": _int(m0.get("height")),
            "audio": str((audio[0].get("languageCode") or audio[0].get("languageTag") or "") if audio else ""),
            "views": _int(md.get("viewCount")), "guid": md.get("guid") or "", "section": md.get("librarySectionID"),
            "title": md.get("title") or "", "year": md.get("year")}


def _same_items(plex, facts):
    """How many library items Plex holds for this title: 1 unless a scan made a duplicate."""
    if facts.get("section") is None:
        return -1
    q = {"guid": facts["guid"]} if facts.get("guid") else {"title": facts["title"], "year": facts.get("year") or ""}
    return len(plex.mc(f"/library/sections/{facts['section']}/all", dict(q, type=1)).get("Metadata") or [])


def _arr_of(row):
    """(client, movie id) of the Radarr movie that holds the row's library file, or None."""
    mods = _offload_mods()
    if not mods:
        return None
    paths, register, redownload = mods
    e = os.environ
    try:
        radarrs, sonarrs = register.clients_from_env()
        arrs = redownload.Arrs(radarrs, sonarrs, paths.parse_path_map(e.get("TIERING_ARR_PATH_MAP")),
                               paths.parse_path_map(e.get("TIERING_PATH_MAP")))
        hit = arrs.find(row["lib_path"])
    except Exception:
        return None
    if not hit or hit.get("kind") != "radarr":
        return None
    return arrs.radarrs[hit["client"]], hit["ids"][0]


def _arr_facts(c, mid):
    """The arr's file record for the movie, what it has queued and how often it grabbed."""
    try:
        m = c.get(f"/api/v3/movie/{mid}") or {}
        f = m.get("movieFile") or {}
        q = c.get("/api/v3/queue/details", movieId=mid) or []
        h = c.get("/api/v3/history/movie", movieId=mid, eventType=1) or []
    except Exception as ex:
        return {"error": type(ex).__name__}
    return {"has": bool(m.get("hasFile")), "path": f.get("path") or "", "size": _int(f.get("size")),
            "cutoff_unmet": bool(f.get("qualityCutoffNotMet")), "queued": len(q) if isinstance(q, list) else -1,
            "grabbed": len(h) if isinstance(h, list) else -1}


def _switch_watch(plex, id, extra_env, budget):
    """Run `--switch-live <id>` and sample the player's session every 3 s while it runs.
    (exit code or None when it was killed at the budget, output, [(seconds, session or None)])."""
    env = dict(os.environ)
    env.update(extra_env or {})
    t0, samples = time.time(), []
    with tempfile.TemporaryFile(mode="w+") as log:
        p = subprocess.Popen([sys.executable, "-m", "offload.runner", "--switch-live", id], stdout=log,
                             stderr=subprocess.STDOUT, env=env, cwd="/app" if os.path.isdir("/app") else None)
        while p.poll() is None and time.time() - t0 < budget:
            samples.append((time.time() - t0, my_session(plex)))
            time.sleep(3)
        rc = p.poll()
        if rc is None:
            p.kill()
            p.wait()
        log.seek(0)
        return rc, log.read(), samples


def _longest_gap(samples):
    """The longest time (s) the server listed no session of the player."""
    worst, start, last = 0.0, None, 0.0
    for t, s in samples:
        if s is None and start is None:
            start = last
        if s is not None and start is not None:
            worst, start = max(worst, t - start), None
        last = t
    return max(worst, last - start) if start is not None else worst


def _reasons(why):
    return ", ".join(f"{n}x {k[:60]}" for k, n in sorted((why or {}).items())) or "none"


def _swap(scn, mode):
    s = _sub_common(scn, mode)
    if not s:
        return
    plex, id, row = s
    rk, mods = str(row["rating_key"]), _offload_mods()
    budget = _int(os.environ.get("E2E_SWAP_BUDGET_S"), 900)
    gap_ok = _int(os.environ.get("E2E_GAP_S"), 45)
    arr = _arr_of(row)
    p0, a0 = _plex_facts(plex, rk), (_arr_facts(*arr) if arr else None)
    dup0 = _same_items(plex, p0)
    man0 = manifest_of(id)
    if not _mark_failed(scn, id, marker=False):
        return
    marked = row_of(id)
    try:
        st, ses, off = _play_near_head_end(plex, row)
        if not check(scn, ses is not None, f"playing near the end of the local head (playMedia HTTP {st}, offset {off // 1000}s)"):
            return
        if mode == "H":
            check(scn, player_cmd(plex, "/player/playback/pause", {"type": "video"}) == 200, "player paused through the proxy")
            ses = wait_session(plex, rk, 30, want_state="paused") or my_session(plex)
            say("INFO", scn, f"player state before the switch: {(ses or {}).get('state') or 'no session'}")
            if not ses:
                say("FAIL", scn, "the session was lost on the pause")
                return
        extra = None
        if mode == "G":
            # the one made-up condition: no release may count as the same cut, so every real
            # candidate of the real search is dropped and nothing qualifies
            extra = {"SUBSTITUTE_RUNTIME_TOL_S": "-1", "SUBSTITUTE_RUNTIME_TOL_FRAC": "-1"}
        t0, vo0, sizes0 = time.time(), ses["vo"], ses["sizes"]
        rc, out, samples = _switch_watch(plex, id, extra, budget)
        detail(f"{scn}: switch-live exit {rc}: {out[-900:]}")
        states = {}
        for _, x in samples:
            k = (x or {}).get("state") or "none"
            states[k] = states.get(k, 0) + 1
        say("INFO", scn, f"--switch-live ran {int(time.time() - t0)} s, exit {rc}; player states seen meanwhile: {states}")
        if mode == "G":
            _no_candidate_checks(scn, plex, id, row, marked, t0, rc, sizes0, p0, a0, arr, man0, mods)
        else:
            _swapped_checks(scn, mode, plex, id, row, t0, rc, vo0, sizes0, samples, p0, a0, dup0, arr, mods, budget, gap_ok)
    finally:
        _put_back(scn, plex, id)
        if mode == "G":
            # the search G made found nothing by design: its "searched recently" mark would stop the next scenario
            try:
                db = sqlite3.connect(os.environ.get("TIERING_DB", "/state/tiering.db"), timeout=30)
                n = db.execute("delete from kv where key=?", (f"substitute_search:{id}",)).rowcount
                db.commit()
                db.close()
                say("INFO", scn, f"put back: the row's search cooldown mark removed ({n})")
            except sqlite3.Error as ex:
                say("INFO", scn, f"the search cooldown mark could not be removed ({type(ex).__name__})")


def _swapped_checks(scn, mode, plex, id, row, t0, rc, vo0, sizes0, samples, p0, a0, dup0, arr, mods, budget, gap_ok):
    rk = str(row["rating_key"])
    new_id = _substitute_of(id)
    new = row_of(new_id) if new_id else None
    if not check(scn, rc == 0 and new is not None, "the switch ended well and a new row took the try row's place"):
        ev = [d for k, d in events_of(id, t0) if k in ("substitute_failed", "auto_switch")]
        say("INFO", scn, f"why not: {[str(d.get('detail') or d.get('reason') or '')[:120] for d in ev][-2:]}; "
            f"dropped candidates: {_reasons((ev[0] if ev else {}).get('why'))}")
        return
    detail(f"{scn}: try row {id} -> {new_id}")
    # 1: the play goes on
    s2, end = my_session(plex), time.time() + 60
    while time.time() < end and not (s2 and s2["rk"] == rk and s2["sizes"] != sizes0):
        time.sleep(3)
        s2 = my_session(plex)
        samples.append((time.time() - t0, s2))
    on_new = bool(s2 and s2["rk"] == rk and _int(new["size"]) in s2["sizes"])
    check(scn, on_new, "1: the session shows the new file (same item, the part has the new size)")
    wait = wait_advancing(plex, rk, 120) if on_new and mode != "H" else None
    first = int(time.time() - t0)
    gap = _longest_gap(samples)
    if mode == "H":
        s3 = my_session(plex)
        check(scn, s3 is not None and s3["rk"] == rk, f"1: the paused player holds the new file (state {(s3 or {}).get('state') or 'no session'})")
    else:
        check(scn, wait is not None, f"1: the picture moves on the new file {first} s after the switch began")
    check(scn, first <= budget, f"1: that is inside the wait a player gets before a read fails ({first} s of {budget} s)")
    check(scn, gap <= gap_ok, f"1: the server never lost the session for long (longest gap {int(gap)} s, allowed {gap_ok} s)")
    ev = [d for k, d in events_of(id, t0) if k == "auto_switch"]
    say("INFO", scn, f"1: the switch itself took {(ev[-1] if ev else {}).get('took_s', '?')} s by its own event; outcome {(ev[-1] if ev else {}).get('outcome')}")
    # 2: Plex keeps the item
    s3 = my_session(plex)
    vo, slack = (s3 or {}).get("vo", -1), 120_000 + int((time.time() - t0) * 1000)
    check(scn, s3 is not None and vo0 - 120_000 <= vo <= vo0 + slack, f"2: the play position was kept ({vo0 // 1000}s before, {vo // 1000}s now)")
    p1, end = _plex_facts(plex, rk), time.time() + 120
    while time.time() < end and p1["sizes"] != [_int(new["size"])]:
        time.sleep(10)
        p1 = _plex_facts(plex, rk)
    check(scn, p1["found"] and p1["medias"] == 1 and p1["parts"] == 1 and p1["sizes"] == [_int(new["size"])],
          f"2: the same rating key holds one file, the new one ({p1['medias']} media, {p1['parts']} parts)")
    check(scn, p1["missing"] == 0, f"2: Plex reports no missing or unreadable file ({p1['missing']})")
    check(scn, p1["views"] == p0["views"] and p1["guid"] == p0["guid"], f"2: the watched count and the match are unchanged (views {p0['views']} -> {p1['views']})")
    dup1 = _same_items(plex, p1)
    check(scn, dup1 == dup0 and dup1 <= 1, f"2: no second item for the title ({dup0} before, {dup1} now)")
    # 4: the pick, by the substitute's own record and by Plex's analysis of the new file
    pk = next((d for k, d in events_of(id, t0) if k == "substitute_pick"), None)
    if not check(scn, pk is not None, "4: the pick was recorded (substitute_pick)"):
        pk = {}
    run, aud, hgt = pk.get("run_s") or [None, None], pk.get("audio") or [None, None], pk.get("height") or [None, None]
    detail(f"{scn}: picked {str(pk.get('title'))[:120]} from {pk.get('source')}; dropped: {[(str(r.get('title'))[:80], r.get('why')) for r in pk.get('rejected') or []]}")
    same_run = bool(run[0] and run[1]) and abs(run[0] - run[1]) <= max(20.0, run[0] * 0.005)
    check(scn, same_run, f"4: the same cut by the first bytes of both files (run time {run[0]} s and {run[1]} s)")
    check(scn, bool(aud[0]) and aud[0] == aud[1], f"4: the same language on the first sound track ({aud[0]} and {aud[1]})")
    say("INFO", scn, f"4: source {pk.get('source')}; picture height {hgt[0]} -> {hgt[1]}; dropped before it: {_reasons(pk.get('why'))}")
    d0, d1 = p0["duration"] / 1000.0, p1["duration"] / 1000.0
    check(scn, d0 > 0 and d1 > 0 and abs(d0 - d1) <= max(20.0, d0 * 0.005), f"4: Plex's own analysis agrees on the run time ({int(d0)} s -> {int(d1)} s)")
    check(scn, p0["audio"] == p1["audio"], f"4: Plex lists the same first sound language ({p0['audio'] or '?'} -> {p1['audio'] or '?'})")
    say("INFO", scn, f"4: Plex's picture height {p0['height']} -> {p1['height']} ({'equal or better' if p1['height'] >= p0['height'] else 'lower'})")
    # 5: the new row is a normal offloaded row (its hash is the runner's work: scenario N)
    old = row_of(id)
    man = manifest_of(new_id) or {}
    stub = new.get("stub_path") or ""
    local = os.stat(stub).st_blocks * 512 if os.path.exists(stub) else -1
    check(scn, new["state"] == "offloaded" and bool(new.get("nzb_path")) and new.get("nzb_path") != row.get("nzb_path"),
          f"5: the new row is offloaded on another release (state {new['state']})")
    check(scn, 0 <= local < _int(new["size"]) // 2, f"5: no full local copy was made ({local * 100 // max(_int(new['size']), 1)}% of the file is on local disk)")
    check(scn, bool(man) and (man.get("pending") is True or bool(new.get("sha256"))),
          f"5: its manifest is {'waiting for the hash build' if man.get('pending') else 'final'} (sha256 on the row: {'yes' if new.get('sha256') else 'not yet'})")
    if mods:
        link = _link_state(new, mods)
        check(scn, link == "ours", f"5: the library path is the new row's link ({link}); name {'kept' if new.get('lib_path') == row.get('lib_path') else 'changed (another extension)'}")
    check(scn, old["state"] == "failed" and old.get("restore_note") == SWAP_NOTE and os.path.basename(old.get("lib_path") or "").startswith(".dead-"),
          "5: the old row is retired (failed, restore note, no library path)")
    # 3: the arr keeps its file and grabs nothing
    if not arr or not a0 or a0.get("error"):
        say("SKIP", scn, "3: no Radarr movie holds the try row's file, or the arr did not answer")
    else:
        a1, end = _arr_facts(*arr), time.time() + 150
        while time.time() < end and not (a1.get("has") and a1.get("size") == _int(new["size"])):
            time.sleep(10)
            a1 = _arr_facts(*arr)
        check(scn, a1.get("has") and a1.get("size") == _int(new["size"]), "3: after its rescan the arr holds a file of the new size")
        check(scn, os.path.dirname(a1.get("path") or "") == os.path.dirname(a0["path"]), f"3: in the same folder (file name {'kept' if a1.get('path') == a0['path'] else 'changed'})")
        check(scn, a1.get("queued") == 0 and a1.get("grabbed") == a0["grabbed"], f"3: the arr queued nothing and grabbed nothing (queue {a1.get('queued')}, grabs {a0['grabbed']} -> {a1.get('grabbed')})")
        check(scn, not a1.get("cutoff_unmet") or a0["cutoff_unmet"], f"3: the new file does not make the arr want an upgrade (cutoff unmet {a0['cutoff_unmet']} -> {a1.get('cutoff_unmet')})")
    # 6: only the owner is told
    al = alerts_since(t0)
    mine = [a for a in al if a.get("id") in (id, new_id)]
    kinds = sorted({str(a.get("kind")) for a in mine})
    check(scn, any(a.get("kind") == "auto_switch" and a.get("id") == id for a in mine), f"6: the owner's alert file has the switch (kinds for this row: {kinds})")
    check(scn, kinds == ["auto_switch"], f"6: and nothing else about it ({len(al)} alert lines in all since the start)")


def _no_candidate_checks(scn, plex, id, row, marked, t0, rc, sizes0, p0, a0, arr, man0, mods):
    # 7: nothing qualifies: the owner is told, and nothing is changed
    check(scn, rc == 1, f"7: --switch-live says it did not switch (exit {rc})")
    fl = next((d for k, d in events_of(id, t0) if k == "substitute_failed"), None)
    if check(scn, fl is not None, "7: the refusal was recorded (substitute_failed)"):
        detail(f"{scn}: dropped: {[(str(r.get('title'))[:80], r.get('why')) for r in fl.get('rejected') or []]}")
        n = sum((fl.get("why") or {}).values())
        if n:
            say("PASS", scn, f"4: every candidate was dropped with its reason ({n} dropped: {_reasons(fl.get('why'))})")
        else:
            say("SKIP", scn, "4: the search offered no candidate at all, so there was no reason to record")
    mine = [a for a in alerts_since(t0) if a.get("id") == id]
    check(scn, any(a.get("kind") == "auto_switch_no_restore_path" for a in mine), f"7: the owner's alert file says so (kinds for this row: {sorted({str(a.get('kind')) for a in mine})})")
    now = row_of(id)
    diff = [k for k in now if k != "updated_ts" and now.get(k) != marked.get(k)]
    check(scn, not diff and not _substitute_of(id), f"7: the row is as it was (fields changed: {diff or 'none'})")
    check(scn, manifest_of(id) == man0 and os.path.exists(row.get("stub_path") or ""), "7: its manifest and stub are untouched")
    if mods:
        back = dict(now, state="offloaded")
        check(scn, _link_state(back, mods) == "ours", "7: the library path is still the row's own link")
    s2 = my_session(plex)
    check(scn, s2 is not None and s2["sizes"] == sizes0, f"7: the player was left on its file, waiting (state {(s2 or {}).get('state') or 'no session'})")
    p1 = _plex_facts(plex, str(row["rating_key"]))
    check(scn, p1["sizes"] == p0["sizes"] and p1["medias"] == p0["medias"], "7: Plex holds the same file as before")
    if arr and a0 and not a0.get("error"):
        a1 = _arr_facts(*arr)
        check(scn, {k: a1.get(k) for k in ("has", "path", "size", "queued", "grabbed")} == {k: a0.get(k) for k in ("has", "path", "size", "queued", "grabbed")},
              "7: the arr holds the same file record and grabbed nothing")


def sc_d():
    """D: the release cannot be fetched and nothing has taken its place yet. As for a local file
    that is missing, a read past the local head fails at once: an error within E2E_D_FAIL_S
    (default 30), never zero-filled bytes, and not the TIERFS_WAIT_S wait for a promote that
    never comes (the runner's `failed` line in the row's fill file ends it). The time to the
    error is recorded. Changes: the try row is failed by hand for the length of D, and a play
    starts. Put back: the play is stopped, then `--mark-failed --undo`."""
    s = _sub_common("D", "D")
    if not s:
        return
    plex, id, row = s
    rk = str(row["rating_key"])
    if not _mark_failed("D", id):
        return
    t0, ev0 = time.time(), events_size()
    try:
        st, ses, off = _play_near_head_end(plex, row)
        if not check("D", ses is not None, f"playing near the end of the local head (playMedia HTTP {st}, offset {off // 1000}s)"):
            return
        head = _int(row["head_len"])
        part = _part(_meta(plex, rk))
        u = urllib.parse.urlparse(plex.base)
        budget = _int(os.environ.get("E2E_D_FAIL_S"), 30)
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=budget + 15)
        got, status, how = b"", 0, ""
        start = time.time()
        try:
            conn.request("GET", part["key"], headers={"X-Plex-Token": plex.token, "Range": f"bytes={head}-{head + MIB - 1}"})
            r = conn.getresponse()
            status = r.status
            if r.status in (200, 206):
                while len(got) < MIB:
                    b = r.read(MIB - len(got))
                    if not b:
                        break
                    got += b
                how = "short body" if len(got) < MIB else "whole range served"
            else:
                how = f"HTTP {r.status}"
        except TimeoutError:
            how = "no answer: the read still waits"
        except (OSError, http.client.HTTPException) as e:
            how = f"connection ended ({type(e).__name__})"
        finally:
            took = time.time() - start
            conn.close()
        say("INFO", "D", f"time to error past the head: {took:.1f} s ({how}; HTTP {status}, {len(got)} of {MIB} bytes)")
        check("D", not (got and not any(got)), f"a read of the first byte past the head got no zero-filled data ({len(got)} bytes)")
        failed = how not in ("whole range served", "no answer: the read still waits")
        check("D", failed and took <= budget, f"the read past the head failed fast, as for a missing local file ({how} after {took:.1f} s; budget {budget} s)")
        kinds = event_kinds(id, t0)
        check("D", "promote_start" not in kinds and row_of(id)["state"] == "failed", "nothing fetched the failed row")
        x = my_session(plex)
        say("INFO", "D", f"player after the error: {(x or {}).get('state') or 'no session'}; tierfs events: {tail_events(ev0, id)}; alerts: {alert_kinds_since(t0) or 'none'}")
    finally:
        _put_back("D", plex, id)


def sc_e():
    """E: the planned alternative takes the row's place during a play. Checks 1 to 6."""
    _swap("E", "E")


def sc_f():
    """F: no planned alternative: the indexers are searched live. Checks 1 to 6."""
    _swap("F", "F")


def sc_g():
    """G: nothing qualifies (check 7): the real search runs, and every candidate is dropped
    because G sets a run-time tolerance no file can meet. No download beyond each candidate's
    first bytes."""
    _swap("G", "G")


def sc_h():
    """H: the switch while the player is paused. Checks 1 to 6."""
    _swap("H", "H")


def sc_fail():
    """fail: mark the try row failed by hand, for a job that then lets the runner run: a failed
    row is never fetched. `unfail` (or the scenario that follows) puts it back."""
    s = setup("fail", need_player=False)
    if s and s[2]["state"] == "offloaded":
        gone = _stop_and_wait(s[0])
        say("INFO", "fail", f"play stopped first ({'no session left' if gone else 'a session is still listed'})")
        _mark_failed("fail", s[1])
    elif s:
        say("SKIP", "fail", f"the try row is {s[2]['state']}, not offloaded")


def sc_unfail():
    """unfail: undo `fail` (the play is stopped first)."""
    s = setup("unfail", need_player=False)
    if s:
        _put_back("unfail", s[0], s[1])
        say("INFO", "unfail", f"try row state {row_of(s[1])['state']}")


def sc_n():
    """N: the row a substitute left is a normal row (check 5). The live runner builds its hash
    (one read of the whole file), then promotes it like any row (a second read), while the play
    goes on. Changes: one play of the try row; the row ends whole. Nothing to put back."""
    if os.environ.get("E2E_SUBSTITUTE") != "1":
        say("SKIP", "N", "waits for the substitute PR (set E2E_SUBSTITUTE=1 once it is deployed)")
        return
    s = setup("N")
    if not s:
        return
    plex, id, row = s
    born = dbro().execute("select ts from events where id=? and kind='substituted' order by seq limit 1", (id,)).fetchone()
    if not born:
        say("SKIP", "N", "no substitute has taken the try row's place")
        return
    if health() is None:
        say("SKIP", "N", "the runner does not answer (paused?): the hash build and the promote are its work")
        return
    t0, wait = float(born[0]), _int(os.environ.get("E2E_N_WAIT_S"), 2400)
    if row["state"] != "whole" and not my_session(plex):
        st, ses, off = _play_near_head_end(plex, row)
        check("N", ses is not None, f"a play of the new file (playMedia HTTP {st})")
    first, lost, n, hashed, bad = my_session(plex), 0, 0, None, None
    end = time.time() + wait
    while time.time() < end:
        kinds = event_kinds(id, t0)
        if hashed is None and "substitute_hashed" in kinds:
            hashed = int(time.time() - t0)
            say("INFO", "N", f"hash build done {hashed} s after the substitute")
        bad = next((k for k in kinds if k in ("substitute_hash_failed", "failed")), None)
        if bad or row_of(id)["state"] == "whole":
            break
        n += 1
        lost += my_session(plex) is None
        time.sleep(10)
    last, cur, kinds = my_session(plex), row_of(id), event_kinds(id, t0)
    if bad or (hashed is None and "substitute_hashed" not in kinds and cur["state"] != "whole"):
        if bad:
            say("FAIL", "N", f"5: the row's {bad} event")
        else:
            say("SKIP", "N", f"the hash build did not end within {wait} s (row state {cur['state']}): run N again")
        return
    man = manifest_of(id) or {}
    check("N", bool(cur.get("sha256")) and "pending" not in man and bool(man.get("chunks_b3")),
          "5: the row has its SHA-256, and its manifest is final with a chunk list")
    if cur["state"] != "whole":
        say("SKIP", "N", f"the promote did not end within {wait} s (row state {cur['state']}, promote started: {'yes' if 'promote_start' in kinds else 'no'}): run N again")
        return
    check("N", "promote_start" in kinds and "promoted" in kinds, "5: the runner promoted it like any row (promote_start, promoted)")
    lp = cur.get("lib_path") or ""
    mods = _offload_mods()
    if mods:
        d = mods[0].disk_paths(lp, mods[0].parse_path_map(os.environ.get("TIERING_PATH_MAP")))
        ok = len(d) == 1 and os.path.isfile(d[0]) and not os.path.islink(d[0]) and os.path.getsize(d[0]) == _int(cur["size"])
        check("N", ok, "5: the library file is a regular file of the row's size")
    al = sorted({str(a.get("kind")) for a in alerts_since(t0) if a.get("id") == id})
    check("N", not [k for k in al if k != "auto_switch"], f"6: no alert about the new row ({al or 'none'})")
    if first and n:
        check("N", lost == 0 and last is not None and last["vo"] > first["vo"],
              f"1: the play went on through the hash build and the promote ({first['vo'] // 1000}s -> {(last or {}).get('vo', 0) // 1000}s, session missing in {lost} of {n} samples)")


# ---- the other ways Plex and the arrs use a file ----------------------------------------------
#
# T, S, Z, M, K and W play the try row, so the first of them that meets it offloaded starts the
# one fetch of the whole file (a promote); the rest run while it is fetched or after. Each prints
# the row state it started on. P, R and audit read only and must leave the row offloaded.

def _wait_s():
    return _int(os.environ.get("E2E_WAIT_S"), 600)


def _meta(plex, rk, **params):
    return (plex.mc(f"/library/metadata/{rk}", params or None).get("Metadata") or [{}])[0]


def _part(md, size=None):
    parts = [p for m in md.get("Media") or [] for p in m.get("Part") or []]
    return next((p for p in parts if size is None or _int(p.get("size")) == size), None)


def _ms_at(md, row, byte):
    """The play position (ms) that holds about this byte of the file."""
    return int(_int(md.get("duration")) * byte / max(_int(row["size"]), 1))


def want_offsets(since_size, id):
    """Offsets of the tierfs want events for `id` written after the file was `since_size` bytes."""
    p = os.environ.get("TIERFS_EVENTS", "")
    out = []
    if not p or not os.path.exists(p):
        return out
    with open(p, "rb") as f:
        f.seek(min(since_size, os.path.getsize(p)))
        for ln in f.read().decode("utf-8", "replace").splitlines():
            try:
                j = json.loads(ln)
            except ValueError:
                continue
            if j.get("id") == id and j.get("ev") == "want":
                out.append(_int(j.get("offset")))
    return out


def wait_advancing(plex, rk, timeout, near_ms=None, tol_ms=120_000):
    """Seconds until the player's offset advances (near `near_ms` when given), or None. Gives up
    early when the session is gone, which is what a read error does to the player."""
    t0, gone = time.time(), 0
    while time.time() - t0 < timeout:
        a, b, adv = advancing(plex, rk, gap=5)
        if adv and (near_ms is None or abs(b["vo"] - near_ms) <= tol_ms):
            return time.time() - t0
        gone = gone + 1 if b is None else 0
        if gone >= 6:
            return None
    return None


def _begin(scn, plex, row):
    """Play the try row on the real player: just before the end of the head when it is not whole
    (so the play crosses into bytes that are not local), else a minute in. The session or None."""
    if row["state"] != "whole":
        st, ses, off = _play_near_head_end(plex, row)
    else:
        off = 60_000
        st, _, _ = play(plex, row["rating_key"], off, server_url())
        ses = wait_session(plex, row["rating_key"], 120) if st == 200 else None
    say("INFO", scn, f"row state at the start: {row['state']}"
        + ("" if row["state"] != "whole" else " (whole: this run proves the Plex side only, not the offload path)"))
    if not check(scn, ses is not None, f"a playing session for the try row (playMedia HTTP {st}, offset {off // 1000}s)"):
        return None
    return ses


def _end(scn, id, t0, ev0):
    """What every play scenario reports at its end: nothing failed, and the state it left."""
    kinds = event_kinds(id, t0)
    check(scn, not [k for k in kinds if k in ("failed", "promote_short_read", "promote_short_remote", "bad_chunk")],
          f"no failure event on the row (events since the start: {sorted(set(kinds)) or 'none'})")
    ev = tail_events(ev0, id)
    say("INFO", scn, f"row state at the end: {row_of(id)['state']}; tierfs events: {ev if ev is not None else 'not visible'}; "
        f"alerts: {alert_kinds_since(t0) or 'none'}")


def health():
    """The runner's /healthz document, or None."""
    hp = os.environ.get("TIERING_HTTP") or "127.0.0.1:8471"
    host, _, port = hp.rpartition(":")
    try:
        with urllib.request.urlopen(f"http://{host if host not in ('', '0.0.0.0') else '127.0.0.1'}:{port}/healthz",
                                    timeout=10) as r:
            return json.loads(r.read(1 << 20))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read(1 << 20))
        except ValueError:
            return None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _offload_mods():
    """The runner's own modules (path map, arr clients), or None outside the tiering container."""
    if os.path.isdir("/app") and "/app" not in sys.path:
        sys.path.insert(0, "/app")
    try:
        from offload import paths, redownload, register
    except Exception:
        return None
    return paths, register, redownload


def _link_state(row, mods):
    """ours | missing | replaced: what stands at the library path of a row that is not whole."""
    paths, register, _ = mods
    d = paths.disk_paths(row.get("lib_path") or "", paths.parse_path_map(os.environ.get("TIERING_PATH_MAP")))
    if not d:
        return "missing"
    return "ours" if len(d) == 1 and register._tierfs_link_id(d[0]) == row["id"] else "replaced"


# ---- T: server transcode ----------------------------------------------------------------------

def _hls_lines(body):
    return [ln.strip() for ln in body.decode("utf-8", "replace").splitlines() if ln.strip() and not ln.startswith("#")]


def _transcode_once(scn, plex, row, md, label, direct_stream, expect):
    """One server transcode of the try row, pulled as an HLS client pulls it (the requests Plex Web
    makes). The transcoder and its reads of the file are the real ones. Always stops the session."""
    sid = "e2e-" + uuid.uuid4().hex[:20]
    hdr = {"X-Plex-Client-Identifier": "e2e-harness-transcode-" + sid[-8:], "X-Plex-Session-Identifier": sid,
           "X-Plex-Product": "Plex Web", "X-Plex-Platform": "Chrome", "X-Plex-Device": "Linux"}
    head, size = _int(row.get("head_len")), _int(row["size"])
    off_s = _ms_at(md, row, min(head + 96 * MIB, size // 2)) // 1000 if row["state"] != "whole" else 300
    base = "/video/:/transcode/universal/"
    params = {"path": f"/library/metadata/{row['rating_key']}", "mediaIndex": 0, "partIndex": 0, "protocol": "hls",
              "offset": off_s, "copyts": 1, "fastSeek": 1, "directPlay": 0, "directStream": direct_stream,
              "directStreamAudio": direct_stream, "location": "lan", "hasMDE": 1, "session": sid,
              "X-Plex-Platform": "Chrome"}
    if not direct_stream:
        params.update({"maxVideoBitrate": 2000, "videoResolution": "1280x720", "videoQuality": 60})
    t0 = time.time()
    try:
        plex.raw(base + "decision", params, hdr, timeout=60)  # Plex Web asks for the decision first; without it later starts get HTTP 400
        st, body = plex.raw(base + "start.m3u8", params, hdr, timeout=120)
        variants = _hls_lines(body)
        if not check(scn, st == 200 and bool(variants), f"{label}: the server started a transcode session (HTTP {st}, "
                     f"{len(variants)} variant playlist(s), start offset {off_s}s)"):
            return
        vpath = variants[0] if variants[0].startswith("/") else base + variants[0]
        vdir = vpath.split("?")[0].rsplit("/", 1)[0] + "/"
        end, segs = time.time() + _wait_s(), []
        while time.time() < end and len(segs) < 3:
            st, body = plex.raw(vpath, None, hdr, timeout=60)
            segs = _hls_lines(body) if st == 200 else []
            if len(segs) < 3:
                time.sleep(3)
        if not check(scn, len(segs) >= 3, f"{label}: the media playlist lists segments ({len(segs)} after {int(time.time() - t0)} s)"):
            return
        got, first = [], None
        for seg in segs[:3]:
            n = 0
            while time.time() < end and not n:
                st, body = plex.raw(seg if seg.startswith("/") else vdir + seg, None, hdr, timeout=120)
                n = len(body) if st == 200 else 0
                if not n:
                    time.sleep(3)
            if n and first is None:
                first = time.time() - t0
            got.append(n)
        check(scn, len(got) == 3 and all(got), f"{label}: 3 media segments were delivered ({sum(got) // 1024} KiB, "
              f"first one {int(first) if first is not None else '?'} s after the start: the wait a viewer sees)")
        mine = [t for t in plex.mc("/transcode/sessions").get("TranscodeSession") or [] if sid in str(t.get("key") or "")]
        if mine:
            t = mine[0]
            say("INFO", scn, f"{label}: video {t.get('videoDecision')}, audio {t.get('audioDecision')}, container "
                f"{t.get('container')}, protocol {t.get('protocol')}, speed {t.get('speed')}")
            if expect:
                check(scn, t.get("videoDecision") == expect, f"{label}: the server's video decision is {expect}")
        else:
            say("INFO", scn, f"{label}: the session is not in /transcode/sessions (decision not read)")
    finally:
        st, _ = plex.raw(base + "stop", {"session": sid}, hdr, timeout=30)
        say("INFO", scn, f"{label}: transcode session stopped (HTTP {st})")


def sc_t():
    """T: Plex transcodes the try row: a forced lower bitrate (video re-encoded), then a different
    container with the streams copied. The transcoder reads the file through tierfs like a play."""
    s = setup("T", need_player=False)
    if not s:
        return
    plex, id, row = s
    md = _meta(plex, row.get("rating_key"))
    if not check("T", bool(row.get("rating_key")) and _int(md.get("duration")) > 0, "Plex lists the try row with a duration"):
        return
    state0, t0, ev0 = row["state"], time.time(), events_size()
    say("INFO", "T", f"row state at the start: {state0}"
        + ("" if state0 != "whole" else " (whole: this run proves the Plex side only, not the offload path)"))
    _transcode_once("T", plex, row, md, "lower bitrate", 0, "transcode")
    _transcode_once("T", plex, row_of(id), md, "other container", 1, None)
    if state0 == "offloaded":
        ev = tail_events(ev0, id)
        if ev is None:
            say("INFO", "T", "no tierfs events file visible here; want events not counted")
        else:
            check("T", ev.get("want", 0) >= 1, f"the transcoder's reads asked for the file (tierfs events: {ev})")
        kinds = event_kinds(id, t0)
        check("T", "promote_start" in kinds, "the runner started fetching the file for the transcode (promote_start)")
    _end("T", id, t0, ev0)


# ---- L: live rebuild of a lost stretch -------------------------------------------------------

def _hls_segments(body):
    """[(duration_s, uri)] of a media playlist."""
    out, dur = [], None
    for ln in body.decode("utf-8", "replace").splitlines():
        ln = ln.strip()
        if ln.startswith("#EXTINF:"):
            try:
                dur = float(ln[8:].split(",")[0])
            except ValueError:
                dur = None
        elif ln and not ln.startswith("#"):
            out.append((dur if dur and dur > 0 else 1.0, ln))
            dur = None
    return out


def first_segment(segs, dur_s, start_s):
    """(index, seconds before it) of the segment a play that starts at `start_s` of a `dur_s` file asks
    for first: Plex may list the whole file even for a session started at an offset."""
    total = sum(d for d, _ in segs)
    skip = total - (dur_s - start_s) if total > dur_s - start_s + 30 else 0.0
    i, acc = 0, 0.0
    while i < len(segs) - 1 and acc + segs[i][0] <= skip:
        acc += segs[i][0]
        i += 1
    return i, acc


class _Viewer:
    """A player at 1x: it starts once `start_s` of media is in, plays while it has media, and
    stalls when it runs out. `stalls` are (media second, seconds waited) after the start."""

    def __init__(self, start_s=10.0):
        self.start_s, self.played, self.buffered = start_s, 0.0, 0.0
        self.last = self.stalled = None
        self.stalls, self.first_frame = [], None

    def tick(self, now):
        if self.last is None:
            return
        dt, self.last = now - self.last, now
        room = self.buffered - self.played
        if dt <= room:
            self.played += dt
        else:
            self.played = self.buffered
            if self.stalled is None:
                self.stalled = now - (dt - room)

    def got(self, now, dur):
        self.tick(now)
        self.buffered += dur
        if self.stalled is not None:
            self.stalls.append((self.played, now - self.stalled))
            self.stalled = None
        if self.last is None and self.buffered >= self.start_s:
            self.last = self.first_frame = now

    def ahead(self, now):
        self.tick(now)
        return self.buffered - self.played


def _qsv_dev():
    import glob
    for vp in sorted(glob.glob("/sys/class/drm/renderD*/device/vendor")):
        try:
            if open(vp).read().strip() == "0x8086": return "/dev/dri/" + vp.split("/")[-3]
        except OSError: pass
    return "/dev/dri/renderD128"


def _decode_lines(path, start_s, length_s):
    r = subprocess.run(["sh", "-c", "ulimit -t 240 && exec nice -n 19 \"$@\"", "sh", "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-init_hw_device", "vaapi=va:" + _qsv_dev(), "-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi", "-threads", "1",
                        "-ss", f"{max(0.0, start_s):.3f}", "-t", f"{length_s:.3f}", "-i", path,
                        "-map", "0:v:0", "-map", "0:a?", "-vf", "scale_vaapi=w=128:h=128:format=nv12,hwdownload,format=nv12",
                        # 1 ms output clock, as MKV's: at 1/fps two sound pictures round into one slot (job 3798o: 400 false lines in 60 s of an original);
                        # the output -t: the input's one starts again where the picture's format changes at a seam
                        "-enc_time_base:v", "1:1000", "-t", f"{length_s:.3f}", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=1800)
    # 12-22: a rebuilt stretch's own SPS gives the decoder a new GPU frame pool at each seam, so ffmpeg rebuilds the filter
    # graph, and a graph that hands GPU frames to the null output cannot be rebuilt (-38): the thumbnails go to memory
    if r.returncode:
        # rc != 0: no GPU decode for this codec (scale_vaapi takes GPU frames only: "-hwaccel qsv" would have decoded on
        # the CPU), killed by the CPU cap, or unreadable. Never a pass, so the check shows "not run" with the reason.
        raise OSError(f"GPU decode rc={r.returncode}: " + (r.stderr.strip().splitlines() or [""])[-1][:120])
    # libva writes its "libva info:" banner to stderr whatever -v says; it is no decode error.
    return [re.sub(r" @ 0x[0-9a-f]+\]", "]", ln) for ln in r.stderr.splitlines() if ln.strip() and not ln.startswith("libva info:")]


def _decode_errors(path, start_s, length_s, original=None):
    """Error lines of a full decode (every stream) of [start_s, start_s + length_s] of `path`. With
    `original` (a copy of the file as it was before the offload) only those its decode of the same span
    does not give too: some releases decode with warnings of their own (a live 12-13 file gave 853)."""
    try:
        lines = _decode_lines(path, start_s, length_s)
        if original and os.path.isfile(original):
            lines = list((collections.Counter(lines) - collections.Counter(_decode_lines(original, start_s, length_s))).elements())
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, mask_paths(f"{type(e).__name__}: {e}")[:160]
    return len(lines), (mask_paths(lines[0])[:160] if lines else "")


def _picture_like(path, original, t):
    """(mean, worst second) of the luma SSIM of 5 s of `path` at `t` against the same show times of `original`. A picture
    shown at a wrong time is compared with its neighbour, so it costs here too. GPU decode of both files, into system
    memory: with GPU pictures ffmpeg sets its filters up again at a join, and the 5 s start over there."""
    gpu, at = ["-hwaccel", "vaapi", "-hwaccel_device", _qsv_dev()], ["-ss", f"{t:.3f}", "-t", "5", "-i"]

    def ff(*a):
        return subprocess.run(["sh", "-c", "ulimit -t 240 && exec nice -n 19 \"$@\"", "sh", "ffmpeg", "-nostdin", "-v", "error", *a,
                               "-f", "null", "-"], capture_output=True, text=True, timeout=600)

    def both(hw):
        return ff(*hw, *at, path, *hw, *at, original, "-an", "-sn", "-lavfi", "[0:v:0][1:v:0]ssim=stats_file=-")
    r = both(gpu)
    # only when the GPU cannot decode the original either: a refilled stretch that alone fails on the GPU stays a failure
    if r.returncode and ff(*gpu, *at, original, "-an", "-sn").returncode:
        print(f"INFO the GPU cannot decode the original at {t:.0f}s: these 5 s of both files are compared on the CPU", flush=True)
        r = both([])
    y = [float(v) for v in re.findall(r"\bY:([0-9.]+)", r.stdout)]
    if r.returncode or len(y) < 48:
        raise OSError(f"rc={r.returncode}, {len(y)} pictures: " + (r.stderr.strip().splitlines() or [""])[-1][:120])
    return sum(y) / len(y), min(sum(y[k:k + 24]) / 24 for k in range(0, len(y) - 23, 24))


def _pcm(path, t, rate=8000):
    r = subprocess.run(["nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", "-ss", f"{t:.3f}", "-t", "5", "-i", path, "-map", "0:a:0",
                        "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"], capture_output=True, timeout=600)
    return array.array("h", r.stdout[:len(r.stdout) // 2 * 2])


def _sound_like(a, b, rate=8000, n=400):
    """(likeness, ms that `a` is late, level difference in dB) of the samples `a` against `b`, looked for up to n samples
    (50 ms) either way; None when either is too short or too quiet to tell."""
    m = min(len(a), len(b))
    a, mid = a[:m], b[n:m - n]
    ea, eb = math.sqrt(sum(v * v for v in a) / max(1, m)), math.sqrt(sum(v * v for v in mid) / max(1, len(mid)))
    if m < 4 * rate or min(ea, eb) < 20:
        return None

    def like(k):
        w = a[n + k:m - n + k]
        return sum(map(operator.mul, w, mid)) / (eb * math.sqrt(len(mid)) * math.sqrt(sum(v * v for v in w)) or 1)
    k = max(range(-n, n + 1), key=like)
    return like(k), 1000 * k / rate, 20 * math.log10(ea / eb)


def _likeness(scn, path, from_s, to_s, original):
    """Records how close the refilled stretch from_s..to_s of `path` is to `original` (the file before the offload): at both
    ends and at three places inside. Fails only what no other release explains: another picture (mean SSIM under 0.9; real
    other releases gave 0.937 and up, the same film 1 s apart 0.65) or sound over 40 ms off. No original: nothing to do."""
    if not (original and os.path.isfile(original)):
        return
    span = max(0.0, to_s - from_s)
    for name, t in (("before", from_s - 15), ("start", from_s - 2), ("inside", from_s + span * 0.25), ("inside", from_s + span * 0.5),
                    ("inside", from_s + span * 0.75), ("end", to_s - 3)):
        t = max(0.0, t)
        try:
            mean, worst = _picture_like(path, original, t)
            snd = _sound_like(_pcm(path, t), _pcm(original, t))
        except (OSError, subprocess.TimeoutExpired) as e:
            check(scn, False, mask_paths(f"{name} at {t:.0f}s: not compared with the original: {type(e).__name__}: {e}")[:220])
            continue
        off = bool(snd) and snd[0] >= 0.5 and abs(snd[1]) > 40
        check(scn, mean >= 0.9 and not off, f"{name} at {t:.0f}s against the original: picture SSIM {mean:.4f}, worst second {worst:.4f}; sound "
              + (f"likeness {snd[0]:.3f}, shift {snd[1]:+.1f} ms, level {snd[2]:+.1f} dB" if snd else "too quiet to tell"))


def _dead_span(id):
    """(first byte, end) of the stretches the runner's test-dead file lists for the row; (0, 0) when none."""
    try:
        spans = json.load(open(os.environ.get("TIERING_TEST_DEAD_FILE") or "/state/test-dead.json")).get(id) or []
        return min(int(s[0]) for s in spans), max(int(s[1]) for s in spans)
    except (OSError, ValueError, AttributeError, TypeError, IndexError):
        return 0, 0


def _lin(xs, ys, x):
    """y at x on the line through the points (xs, ys), both rising; held at the ends."""
    i = bisect.bisect_right(xs, x)
    if i == 0 or i == len(xs):
        return ys[-1 if i else 0]
    return ys[i - 1] + (ys[i] - ys[i - 1]) * (x - xs[i - 1]) / (xs[i] - xs[i - 1])


def _ebml(b, i=0, end=None):
    """The elements (id, data start, data end) of one level of EBML in b[i:end]; the end of the last may lie past b."""
    end = len(b) if end is None else end
    try:
        while i < end:
            n = 9 - b[i].bit_length()
            eid, i = int.from_bytes(b[i:i + n], "big"), i + n
            m = 9 - b[i].bit_length()
            size, i = int.from_bytes(b[i:i + m], "big") & ((1 << 7 * m) - 1), i + m
            if size == (1 << 7 * m) - 1:  # unknown size: to the end
                size = end - i
            yield eid, i, i + size
            i += size
    except IndexError:  # a header cut by the end of b
        return


def _mkv_cues(read):
    """[(second, byte)] from the Matroska file's own index (the Cues the SeekHead points at); `read(start, length)` gives
    bytes. Raises ValueError, IndexError or KeyError when the file has none or it cannot be read."""
    head = read(0, 1 << 16)
    seg = next(s for e, s, _ in _ebml(head) if e == 0x18538067)
    top = {e: (s, f) for e, s, f in _ebml(head, seg)}
    scale = 1_000_000
    for e, s, f in _ebml(head, *top[0x1549A966]):
        if e == 0x2AD7B1:
            scale = int.from_bytes(head[s:f], "big")
    at = None
    for e, s, f in _ebml(head, *top[0x114D9B74]):
        k = {x: head[a:z] for x, a, z in _ebml(head, s, f)}
        if e == 0x4DBB and int.from_bytes(k[0x53AB], "big") == 0x1C53BB6B:
            at = seg + int.from_bytes(k[0x53AC], "big")
    s, f = next((s, f) for _, s, f in _ebml(read(at, 16)))
    if f > 32 * MIB:
        raise ValueError("the Cues are too big")
    blob = read(at, f)
    pts = {}
    for e, s1, f1 in _ebml(blob, s, f):
        if e != 0xBB:
            continue
        sub = {x: (a, z) for x, a, z in _ebml(blob, s1, f1)}
        t = int.from_bytes(blob[slice(*sub[0xB3])], "big")
        for x, a, z in _ebml(blob, *sub[0xB7]):
            if x == 0xF1:
                pts.setdefault(seg + int.from_bytes(blob[a:z], "big"), t * scale / 1e9)
    out = []
    for b, t in sorted(pts.items()):
        if not out or t > out[-1][0]:
            out.append((t, b))
    if len(out) < 2:
        raise ValueError("fewer than two cue points")
    return out


def _direct_play(v, cues, a, b, end_s, read, clock=time.time, sleep=time.sleep, budget_s=900, ahead_s=10.0, chunk_s=2.0):
    """A direct-play viewer: reads the file from byte `a` to `b` in pieces of about `chunk_s` of play (the cues say how
    many bytes), never more than `ahead_s` ahead of what it has played, until `end_s` (play seconds) is played. `read(start,
    length)` gives (bytes got, their sha256); a piece that does not come whole is asked again for `budget_s`. Returns the
    byte reached and (start, length, sha256) of every piece, for `v`'s stalls."""
    ts, bs = [c[0] for c in cues], [c[1] for c in cues]
    t0, pos, got = _lin(bs, ts, a), a, []
    while pos < b and t0 + v.played < end_s:
        room = v.ahead(clock())
        if room > ahead_s:
            sleep(min(room - ahead_s, 1))
            continue
        nxt = min(b, pos + 8 * MIB, max(pos + 65536, int(_lin(ts, bs, _lin(bs, ts, pos) + chunk_s))))
        give_up, n, sha = clock() + budget_s, 0, ""
        while n != nxt - pos and clock() < give_up:
            n, sha = read(pos, nxt - pos)
            if n != nxt - pos:
                sleep(2)
        if n != nxt - pos:
            break
        v.got(clock(), _lin(bs, ts, nxt) - _lin(bs, ts, pos))
        got.append((pos, n, sha))
        pos = nxt
    return pos, got


def _unlike_reads(row, got):
    """Start of every read in `got` (start, length, sha256) whose bytes differ from the same bytes of the file now."""
    return [st for st, n, sha in got if _local_sha(row, st, n) != sha]


def sc_l():
    """L: a stretch of a row is gone from Usenet (the runner's test-dead file lists it) and a server
    transcode plays through it at 1x like a viewer, with no player: the live stitch must rebuild the
    stretch from another release ahead of the reader. Env: E2E_L_ID (the row; default the try row),
    E2E_L_FROM_S and E2E_L_TO_S (the stretch in play seconds; default from the test-dead bytes),
    E2E_L_START_S (where the play starts; default 60 s before the end of the head), E2E_L_STALL_S
    (longest wait a viewer may see after the start, default 5), E2E_L_DIRECT (1: stream copy, the
    default; 0: a re-encode; 2: no conversion, a player that reads the part itself, from the cue
    at or before the start, 1x; for the files Plex refuses to convert, such as Dolby Vision profile 5
    (the bytes it read must be those of the rebuilt file)), E2E_L_WHOLE_S (how long to wait for the row to be whole after, default
    2400), E2E_L_ORIGINAL (a copy of the file before the offload: the seam's decode may give only the
    errors that its own does too, and the stretch is compared with it: picture and sound), E2E_L_SOURCE (torrent: the row's verified torrent copy must bring the
    stretch, so the torrent starts, no rebuild runs and the file is byte-identical to the release after).
    Then the alerts, the row's events and a full decode of the seam."""
    scn = "L"
    plex = Plex()
    id = os.environ.get("E2E_L_ID") or try_id()
    row = row_of(id) if id else None
    if not check(scn, bool(row) and row["state"] in ("offloaded", "promoting"),
                 f"the row is offloaded (state {row['state'] if row else 'not found'})"):
        return
    md = _meta(plex, row.get("rating_key"))
    dur_s = _int(md.get("duration")) / 1000
    if not check(scn, dur_s > 0, "Plex lists the row with a duration"):
        return
    lo, hi = _dead_span(id)
    if not check(scn, hi > lo, "the test-dead file lists a lost stretch for the row"):
        return
    from_s = float(os.environ.get("E2E_L_FROM_S") or _ms_at(md, row, lo) / 1000)
    to_s = float(os.environ.get("E2E_L_TO_S") or _ms_at(md, row, hi) / 1000)
    head_s = _ms_at(md, row, _int(row.get("head_len"))) / 1000
    start_s = float(os.environ.get("E2E_L_START_S") or max(0.0, head_s - 60))
    end_s = min(dur_s - 30, to_s + 60)
    max_stall = float(os.environ.get("E2E_L_STALL_S") or 5)
    direct = _int(os.environ.get("E2E_L_DIRECT"), 1)
    say("INFO", scn, f"play {start_s:.0f}s to {end_s:.0f}s; head ends near {head_s:.0f}s; lost stretch "
        f"{from_s:.0f}s to {to_s:.0f}s ({(hi - lo) >> 20} MiB); {'direct play' if direct == 2 else 'stream copy' if direct else 're-encode'}")
    t0, ev0 = time.time(), events_size()
    sid = "e2e-l-" + uuid.uuid4().hex[:18]
    hdr = {"X-Plex-Client-Identifier": "e2e-harness-live-" + sid[-8:], "X-Plex-Session-Identifier": sid,
           "X-Plex-Product": "Plex Web", "X-Plex-Platform": "Chrome", "X-Plex-Device": "Linux"}
    base = "/video/:/transcode/universal/"
    params = {"path": f"/library/metadata/{row['rating_key']}", "mediaIndex": 0, "partIndex": 0, "protocol": "hls",
              "offset": int(start_s), "copyts": 1, "fastSeek": 1, "directPlay": 0, "directStream": direct,
              "directStreamAudio": direct, "location": "lan", "hasMDE": 1, "session": sid, "X-Plex-Platform": "Chrome"}
    if not direct:
        params.update({"maxVideoBitrate": 8000, "videoResolution": "1920x1080", "videoQuality": 80})
    v = _Viewer()
    gone_at, got, tl = None, [], None
    refused, listed, ended = [], [], []  # mode 2: reads not answered in full; each look for the session (found or not); session-ended answers
    blocked = {"since": None, "longest": 0.0, "stop": False}
    try:
        if direct == 2:
            cid, size = hdr["X-Plex-Client-Identifier"], _int(row["size"])
            part = _part(md)
            raw = plex.raw

            def watch_raw(path, *a, **k):  # a session Plex ended says so in its answer to a timeline report
                st, body = raw(path, *a, **k)
                if path == "/:/timeline" and (b"terminationCode" in body or b"terminationText" in body):
                    ended.append(body[:120])
                return st, body
            plex.raw = watch_raw
            looked = [0.0]

            def look():  # Plex must list the viewer as a player of the row
                listed.append(any((m.get("Session") or {}).get("id") == sid or (m.get("Player") or {}).get("machineIdentifier") == cid
                                  for m in plex.mc("/status/sessions").get("Metadata") or []))

            def read(start, length):  # the request a direct-play client sends; asked again until it is whole
                if time.time() - looked[0] > 10:
                    looked[0] = time.time()
                    look()
                out = {}
                _range_read(plex, part["key"], start, length, out, cid, sid)
                if out.get("status") == 206 and out.get("n") == length:
                    return length, out["sha"]
                refused.append((out.get("status") or out.get("error") or "no answer", out.get("n", 0), length, round(start_s + v.played)))
                return 0, ""

            def index_read(start, length):
                out = {"buf": bytearray()}
                _range_read(plex, part["key"], start, length, out, cid)
                return bytes(out["buf"])
            try:
                cues = _mkv_cues(index_read)
            except (ValueError, IndexError, KeyError, StopIteration, AttributeError, TypeError) as e:
                check(scn, False, f"the file's index (Matroska cues) is readable through Plex: {type(e).__name__}")
                return
            if cues[-1][0] < dur_s:
                cues.append((dur_s, size))
            # a player seeks to the cue at or before the start
            k = max(bisect.bisect_right([c[0] for c in cues], start_s) - 1, 0)
            start_s, a = cues[k]
        else:
            plex.raw(base + "decision", params, hdr, timeout=60)
            st, body = plex.raw(base + "start.m3u8", params, hdr, timeout=120)
            variants = _hls_lines(body)
            if not check(scn, st == 200 and bool(variants), f"the server started a transcode session (HTTP {st})"):
                return
            vpath = variants[0] if variants[0].startswith("/") else base + variants[0]
            vdir = vpath.split("?")[0].rsplit("/", 1)[0] + "/"
            segs, wait_end = [], time.time() + _wait_s()
            while time.time() < wait_end and not segs:
                st, body = plex.raw(vpath, None, hdr, timeout=60)
                segs = _hls_segments(body) if st == 200 else []
                if not segs:
                    time.sleep(2)
            if not check(scn, bool(segs), f"the media playlist lists segments ({len(segs)})"):
                return
            # Plex may list the whole file even when the session starts at `offset`: asking for segment 0 then
            # restarts the transcode at the start of the file, and the play never comes near the stretch
            i, acc = first_segment(segs, dur_s, start_s)
            say("INFO", scn, f"the playlist holds {len(segs)} segments ({sum(d for d, _ in segs):.0f}s); the play starts at "
                f"segment {i} ({acc:.0f}s)")

        def watch_tierfs():  # a transcode blocked on tierfs is a stall to come, whatever the segments say
            while not blocked["stop"]:
                n, now = tierfs_metrics().get("tierfs_waiting_reads"), time.time()
                if n:
                    blocked["since"] = blocked["since"] or now
                    blocked["longest"] = max(blocked["longest"], now - blocked["since"])
                else:
                    blocked["since"] = None
                time.sleep(2)
        def report_timeline():  # a real player tells Plex where it is every ~10 s; the runner reads that (viewOffset)
            while not blocked["stop"]:
                now, last = time.time(), v.last
                room = v.buffered - v.played
                pos = v.played if last is None else v.played + min(now - last, room)
                state = "playing" if last is not None and now - last < room else "buffering"
                plex.raw("/:/timeline", {"ratingKey": row["rating_key"], "key": f"/library/metadata/{row['rating_key']}",
                                         "state": state, "time": int((start_s + pos) * 1000),
                                         "duration": int(dur_s * 1000), "hasMDE": 1}, hdr, timeout=10)
                time.sleep(10)

        def plex_pos():
            ses = [m for m in plex.mc("/status/sessions").get("Metadata") or []
                   if (m.get("Session") or {}).get("id") == sid
                   or (m.get("Player") or {}).get("machineIdentifier") == hdr["X-Plex-Client-Identifier"]]
            return f"Plex lists it at {_int(ses[0].get('viewOffset')) / 1000:.0f}s" if ses else "Plex lists no session"
        m0 = tierfs_metrics()
        threading.Thread(target=watch_tierfs, name="e2e-l-tierfs", daemon=True).start()
        tl = threading.Thread(target=report_timeline, name="e2e-l-timeline", daemon=True)
        tl.start()
        seg_budget = _int(os.environ.get("E2E_SWAP_BUDGET_S"), 900)
        last_seen = time.time()
        if direct == 2:
            _, got = _direct_play(v, cues, a, size, end_s, read, budget_s=seg_budget)
            v.got(time.time(), 0)  # a wait still open when the play ends (reads that died) is a stall; before the look: a slow list is no stall
            look()
        # the loop below is the HLS viewer; direct play (2) has none of its state
        while direct != 2 and i < len(segs) and start_s + v.played < end_s:
            room = v.ahead(time.time())
            if room > 30:
                time.sleep(min(room - 30, 10))
                continue
            dur, uri = segs[i]
            got, give_up = 0, time.time() + seg_budget
            while not got and time.time() < give_up:
                st, data = plex.raw(uri if uri.startswith("/") else vdir + uri, None, hdr, timeout=120)
                got = len(data) if st == 200 else 0
                if got:
                    break
                time.sleep(2)
                if time.time() - last_seen > 20:  # still a session?
                    mine = [t for t in plex.mc("/transcode/sessions").get("TranscodeSession") or []
                            if sid in str(t.get("key") or "")]
                    if mine:
                        last_seen = time.time()
                    elif time.time() - last_seen > 60:
                        gone_at = start_s + v.played
                        break
            if not got:
                break
            last_seen = time.time()  # a segment came: the session is alive
            v.got(time.time(), dur)
            i += 1
            if i % 30 == 0:
                say("INFO", scn, f"at {start_s + v.played:.0f}s, {v.buffered - v.played:.0f}s buffered, "
                    f"{len(v.stalls)} stall(s) so far; {plex_pos()}")
        reached = start_s + v.played
        check(scn, gone_at is None, "the transcoder kept running (a viewer would see a conversion error)"
              + ("" if gone_at is None else f": it ended at {gone_at:.0f}s"))
        check(scn, reached >= min(end_s, to_s + 30), f"playback passed the lost stretch (reached {reached:.0f}s, "
              f"stretch ends {to_s:.0f}s)")
        late = [(round(start_s + p), round(w, 1)) for p, w in v.stalls]
        say("INFO", scn, f"first picture {v.first_frame - t0:.0f}s after the start; stalls (play second, seconds): "
            f"{late or 'none'}" if v.first_frame else "no picture")
        check(scn, all(w <= max_stall for _, w in v.stalls),
              f"no wait longer than {max_stall:.0f}s after the start (longest {max([w for _, w in v.stalls] or [0]):.1f}s)")
        viewer_ok = (gone_at is None and reached >= min(end_s, to_s + 30)
                     and all(w <= max_stall for _, w in v.stalls))
        if direct == 2:
            bound = float(os.environ.get("E2E_L_TIERFS_WAIT_S") or 30)
            # a start inside the lost stretch waits for the rebuild: no limit there, but a picture must come
            check(scn, v.first_frame is not None and (lo <= a < hi or v.first_frame - t0 <= bound),
                  f"the first picture came within {bound:g}s ({'none' if v.first_frame is None else f'{v.first_frame - t0:.0f}s'})")
            check(scn, not refused, "Plex answered every read in full" + ("" if not refused else f" ({len(refused)} not: " + "; ".join(
                f"{'HTTP ' if isinstance(w, int) else ''}{w}, {n} of {ln} bytes, at {sec}s" for w, n, ln, sec in refused[:5]) + ")"))
            check(scn, any(b0 < hi and b0 + n > lo for b0, n, _ in got), f"a read covered the lost stretch (bytes {lo} to {hi})")
            check(scn, bool(listed) and listed[-1], f"Plex listed the viewer's session while it played, at the last look too ({sum(listed)} of {len(listed)} look(s))")
            check(scn, not ended, "Plex did not end the viewer's session" + (f": {ended[0]!r}" if ended else ""))
    finally:
        if direct != 2:
            st, _ = plex.raw(base + "stop", {"session": sid}, hdr, timeout=30)
            say("INFO", scn, f"transcode session stopped (HTTP {st})")
        blocked["stop"] = True
        time.sleep(5)  # a read still blocked when the session stopped counts its wait as it ends
        if direct == 2:  # the player stops: it says where it was, once its reports have ended and before the resume point is put back
            if tl:
                tl.join(10)
            room = v.buffered - v.played
            pos = v.played if v.last is None else v.played + min(time.time() - v.last, room)
            st, _ = plex.raw("/:/timeline", {"ratingKey": row["rating_key"], "key": f"/library/metadata/{row['rating_key']}",
                                             "state": "stopped", "time": int((start_s + pos) * 1000),
                                             "duration": int(dur_s * 1000), "hasMDE": 1}, hdr, timeout=5)
            say("INFO", scn, f"the player stopped at {start_s + pos:.0f}s (HTTP {st})")
        # here, not after the wait for the whole file: a job that ends early must not leave the title on deck (the runner restores those)
        was, seen = _int(md.get("viewOffset")), _int(md.get("viewCount"))
        if was:  # the owner's own place in it
            st, _ = plex.raw("/:/progress", {"key": row["rating_key"], "identifier": PROVIDER, "time": was, "state": "stopped"})
        elif not seen:
            st, _ = plex.raw("/:/unscrobble", {"key": row["rating_key"], "identifier": PROVIDER})
        # shortcut: a title the owner had watched to the end keeps this run's resume point, until the tests play as their own user
        say("INFO", scn, "watched before: this run's resume point stays" if seen and not was else f"resume point put back to {was // 1000}s (HTTP {st})")
    bound = float(os.environ.get("E2E_L_TIERFS_WAIT_S") or 30)
    n0, _ = waits_over(m0, bound)
    n1, le = waits_over(tierfs_metrics(), bound)
    if check(scn, n0 is not None and n1 is not None, "tierfs reports its read waits (/metrics)"):
        ok = n1 - n0 == 0 and blocked["longest"] <= bound
        what = (f"player read waits on tierfs longer than {le:g}s: {n1 - n0:.0f}; longest blocked "
                f"span seen: {blocked['longest']:.0f}s")
        if ok or not viewer_ok:
            check(scn, ok, f"no player read waited on tierfs longer than {le:g}s ({what})")
        else:  # the transcoder ran ahead of the viewer and waited on the rebuild there: no one saw it
            say("INFO", scn, f"{what}, all ahead of the viewer: playback passed the stretch with no stall "
                f"over {max_stall:.0f}s")
    al = alert_kinds_since(t0, id)
    tor = os.environ.get("E2E_L_SOURCE") == "torrent"
    if tor:
        check(scn, "torrent_started" in event_kinds(id, t0), "the row's torrent copy started")
        check(scn, not al.get("live_rebuild_started"), f"no rebuild ran: the torrent brought the stretch (alerts: {al or 'none'})")
    else:
        check(scn, al.get("live_rebuild_started", 0) >= 1, f"the live_rebuild_started alert was raised (alerts: {al or 'none'})")
    check(scn, not al.get("live_rebuild_failed"), "no live_rebuild_failed alert")
    _test_over(id)
    whole_by = time.time() + _whole_wait(al.get("live_rebuild_failed"))
    r = row_of(id)
    while r and r["state"] != "whole" and time.time() < whole_by:
        time.sleep(15)
        r = row_of(id)
    if not check(scn, bool(r) and r["state"] == "whole", f"the row is whole again (state {r['state'] if r else '?'}, "
                 f"{time.time() - t0:.0f}s after the start)"):
        _end(scn, id, t0, ev0)
        return
    if direct == 2:  # what the viewer was given while the stretch was rebuilt is what the file holds now
        bad = _unlike_reads(r, got)
        check(scn, bool(got) and not bad, f"the {sum(n for _, n, _ in got) >> 20} MiB the viewer read ({len(got)} reads) are the "
              f"bytes of the rebuilt file" + (f": the read at byte {bad[0]} differs ({len(bad)} of {len(got)})" if bad else ""))
    if tor and row.get("sha256"):
        check(scn, _local_sha(r, 0, r["size"]) == row["sha256"], "the file is byte-identical to the release (sha256)")
    n, first = _decode_errors(r["lib_path"], from_s - 20, (to_s - from_s) + 40, os.environ.get("E2E_L_ORIGINAL"))
    check(scn, n == 0, f"a full decode of the seam ({from_s - 20:.0f}s to {to_s + 20:.0f}s) is clean "
          f"({'not run: ' + first if n is None else str(n) + ' error line(s)'}{': ' + first if n else ''})")
    _likeness(scn, r["lib_path"], from_s, to_s, os.environ.get("E2E_L_ORIGINAL"))
    _end(scn, id, t0, ev0)


def fetch_resuming(base, token, path, size, budget_s, read_timeout_s=120, client="e2e-harness-download", sink=None):
    """Download `path` (query included) the way the Plex app's download queue does: one GET, and when the
    server goes quiet for `read_timeout_s` or drops the connection, the same GET again from the byte reached
    (Range), until all `size` bytes came (0: the length the first reply gives) or `budget_s` ran out. A
    server that answers a resume with the whole file (200) is read again from the start. `sink`, a binary
    file, gets the bytes. Returns (bytes, sha256 hex, longest wait for data in seconds, resumes, last error;
    "" once every byte came)."""
    u = urllib.parse.urlparse(base)
    h, n, longest, resumes, err = hashlib.sha256(), 0, 0.0, -1, ""
    end = last = time.time()
    end += budget_s
    while (not size or n < size) and time.time() < end:
        resumes += 1
        if resumes:
            time.sleep(2)
        hdr = {"X-Plex-Token": token, "X-Plex-Client-Identifier": client, "X-Plex-Platform": "Android"}
        if n:
            hdr["Range"] = f"bytes={n}-"
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=read_timeout_s)
        try:
            conn.request("GET", path, headers=hdr)
            r = conn.getresponse()
            if r.status == 200:
                size = size or _int(r.getheader("Content-Length"))
                if n:
                    h, n = hashlib.sha256(), 0
                    if sink:
                        sink.seek(0)
                        sink.truncate()
            elif r.status != 206 or not n:
                err = f"HTTP {r.status}"
                if r.status < 500:
                    break  # a refusal, not a server that is busy: asking again changes nothing
                continue
            while not size or n < size:
                b = r.read(min(MIB, size - n) if size else MIB)
                if not b:
                    if size:
                        err = "the server ended the reply early"
                    else:
                        size = n  # a reply with no length ends where the file does
                    break
                now = time.time()
                longest, last = max(longest, now - last), now
                h.update(b)
                if sink:
                    sink.write(b)
                n += len(b)
        except (OSError, http.client.HTTPException) as e:  # a quiet server raises TimeoutError (an OSError)
            err = type(e).__name__
        finally:
            conn.close()
    done = bool(size) and n >= size
    if not done:
        longest = max(longest, time.time() - last)
    return n, h.hexdigest(), longest, max(resumes, 0), "" if done else err


def sc_ld():
    """LD: the Plex app's Download of a row with a lost stretch (the test-dead file lists it, as for L), with
    no player: the server reads the file at full speed, the promote meets the stretch, and the live stitch
    must rebuild it while the download waits and asks again from where it got to (fetch_resuming). Pass:
    every byte comes within E2E_LD_BUDGET_S (default 2400), the download equals the file on disk once the
    row is whole (the rebuilt stretch: never zeros or bytes that are not in the file), a decode of the
    stretch is clean, live_rebuild_started was raised and live_rebuild_failed was not. Env: E2E_LD_ID
    (default E2E_L_ID, then the try row), E2E_LD_READ_TIMEOUT_S (default 120), E2E_LD_STALL_S (longest
    wait for data allowed; default the budget), E2E_L_WHOLE_S (default 2400)."""
    scn = "LD"
    plex = Plex()
    id = os.environ.get("E2E_LD_ID") or os.environ.get("E2E_L_ID") or try_id()
    row = row_of(id) if id else None
    if not check(scn, bool(row) and row["state"] == "offloaded",
                 f"the row is offloaded (state {row['state'] if row else 'not found'})"):
        return
    lo, hi = _dead_span(id)
    if not check(scn, hi > lo, "the test-dead file lists a lost stretch for the row"):
        return
    md, size = _meta(plex, row.get("rating_key")), _int(row["size"])
    part = _part(md, size)
    if not check(scn, part is not None, "Plex has a part of the row's size"):
        return
    from_s, to_s = _ms_at(md, row, lo) / 1000, _ms_at(md, row, hi) / 1000
    budget = _int(os.environ.get("E2E_LD_BUDGET_S"), 2400)
    say("INFO", scn, f"download {size >> 20} MiB through the lost stretch {from_s:.0f}s to {to_s:.0f}s "
        f"({(hi - lo) >> 20} MiB); budget {budget}s")
    t0, ev0 = time.time(), events_size()
    keep = os.environ.get("E2E_LD_KEEP")  # a path: the downloaded bytes are kept there, compared and decoded
    sink = open(keep, "w+b") if keep else None
    n, sha, gap, resumes, err = fetch_resuming(plex.base, plex.token, part["key"] + "?download=1", size, budget,
                                               _int(os.environ.get("E2E_LD_READ_TIMEOUT_S"), 120), sink=sink)
    if sink:
        sink.close()
    check(scn, n == size, f"received {n} of {size} bytes in {time.time() - t0:.0f}s ({resumes} resume(s)"
          f"{'; last error ' + err if err else ''})")
    stall = float(os.environ.get("E2E_LD_STALL_S") or budget)
    check(scn, gap <= stall, f"the longest wait for data was {gap:.0f}s (bound {stall:.0f}s)")
    al = alert_kinds_since(t0, id)
    check(scn, al.get("live_rebuild_started", 0) >= 1, f"the live_rebuild_started alert was raised (alerts: {al or 'none'})")
    check(scn, not al.get("live_rebuild_failed"), "no live_rebuild_failed alert")
    _test_over(id)
    whole_by = time.time() + _whole_wait(al.get("live_rebuild_failed") or n != size)
    r = row_of(id)
    while r and r["state"] != "whole" and time.time() < whole_by:
        time.sleep(15)
        r = row_of(id)
    if not check(scn, bool(r) and r["state"] == "whole", f"the row is whole again (state {r['state'] if r else '?'}, "
                 f"{time.time() - t0:.0f}s after the start)"):
        _end(scn, id, t0, ev0)
        return
    if n == size:
        same = _local_sha(r, 0, size) == sha
        check(scn, same, "the download is byte-identical to the file on disk now")
        if not same and keep:
            say("INFO", scn, "where the download differs from the file on disk: " + _diff_ranges(keep, r["lib_path"]))
        say("INFO", scn, "the download " + ("equals" if sha == row.get("sha256") else "differs from")
            + " the original release (a rebuilt stretch differs)")
    nerr, first = _decode_errors(r["lib_path"], from_s - 20, (to_s - from_s) + 40, os.environ.get("E2E_L_ORIGINAL"))
    check(scn, nerr == 0, f"a full decode of the stretch ({from_s - 20:.0f}s to {to_s + 20:.0f}s) is clean "
          f"({'not run: ' + first if nerr is None else str(nerr) + ' error line(s)'}{': ' + first if nerr else ''})")
    _likeness(scn, r["lib_path"], from_s, to_s, os.environ.get("E2E_L_ORIGINAL"))
    if keep and n == size:  # the copy a device would have, not only the server's file
        nerr, first = _decode_errors(keep, from_s - 20, (to_s - from_s) + 40, os.environ.get("E2E_L_ORIGINAL"))
        check(scn, nerr == 0, f"a full decode of the same stretch of the downloaded copy is clean "
              f"({'not run: ' + first if nerr is None else str(nerr) + ' error line(s)'}{': ' + first if nerr else ''})")
    if keep:
        with contextlib.suppress(OSError):
            os.unlink(keep)
    _end(scn, id, t0, ev0)


def _diff_ranges(a, b, limit=12):
    """The MiB blocks where files a and b differ, merged into ranges: 'lo-hi MiB, ...'."""
    out = []
    with open(a, "rb") as fa, open(b, "rb") as fb:
        i = 0
        while True:
            x, y = fa.read(MIB), fb.read(MIB)
            if not x and not y:
                break
            if x != y:
                if out and out[-1][1] == i - 1:
                    out[-1][1] = i
                else:
                    out.append([i, i])
            i += 1
    return ", ".join(f"{lo}-{hi} MiB" for lo, hi in out[:limit]) + (f" (+{len(out) - limit} more)" if len(out) > limit else "") \
        if out else "nowhere (only the length)"


# ---- LT: converted downloads through a lost stretch -----------------------------------------------

DQ_CLIENT = "e2e-harness-convert"
# What the iOS app sent for a converted download (720p 4 Mbps), as the server's request log showed it on 12-13.
DQ_PARAMS = {"directPlay": "0", "directStream": "0", "directStreamAudio": "1", "protocol": "http", "fastSeek": "1",
             "mediaIndex": "0", "partIndex": "0", "mediaBufferSize": "50000", "hasMDE": "1", "subtitleSize": "0",
             "videoQuality": "100", "videoResolution": "1280x720", "audioBoost": "0", "autoAdjustSubtitle": "0",
             "maxVideoBitrate": "4000", "copyts": "1", "location": "lan"}
# For the offload, conversions differ in how fast the server reads the file: one that keeps the video and
# converts only the audio reads near disk speed, a re-encode reads at the encoder's speed, and several can run
# at once. These cover both ends and the app's usual choices; E2E_LT_RUNS can give any other settings.
DQ_PROFILES = {
    "720p-4M": {},
    "1080p-20M": {"videoResolution": "1920x1080", "maxVideoBitrate": "20000"},
    "480p-1.5M": {"videoResolution": "720x480", "maxVideoBitrate": "1500"},
    "copy-video": {"directStream": "1", "videoResolution": "3840x2160", "maxVideoBitrate": "200000"},
}


def _dq(plex, method, path, params=None, timeout=30):
    """(status, MediaContainer dict) of a download queue call, made as the iOS app makes it. Never raises."""
    url = plex.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
    h = {"Accept": "application/json", "X-Plex-Token": plex.token, "X-Plex-Client-Identifier": DQ_CLIENT,
         "X-Plex-Product": "Plex for iOS", "X-Plex-Platform": "iOS", "X-Plex-Device": "iPad"}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method=method, headers=h), timeout=timeout) as r:
            st, body = r.status, r.read(8 << 20)
    except urllib.error.HTTPError as e:
        return e.code, {}
    except (urllib.error.URLError, OSError, http.client.HTTPException):
        return 0, {}
    try:
        return st, (json.loads(body).get("MediaContainer") or {}) if body else {}
    except (ValueError, AttributeError):
        return st, {}


def _first(v):
    """Plex's JSON gives a child element as a list or as one object."""
    return (v[0] if v else {}) if isinstance(v, list) else (v or {})


def convert_download(plex, rk, sink, budget_s, params=None, poll_s=10, read_timeout_s=120, log=None):
    """The app's converted download of item `rk` through the server's download queue: get the queue, add the
    item with the conversion settings (DQ_PARAMS with `params` over them), wait while the server converts it,
    fetch the result into `sink` (a binary file; resuming like the app), then take the item off the queue.
    Returns a dict: status (the item's last status), error, decision and transcode (the item's DecisionResult
    and TranscodeSession), n, sha, gap (longest wait for data while fetching), resumes, fetch_err, secs."""
    out = {"status": "", "error": "", "decision": {}, "transcode": {}, "n": 0, "sha": "", "gap": 0.0, "resumes": 0,
           "fetch_err": "", "secs": 0}
    t0 = time.time()
    end = t0 + budget_s
    st, mc = _dq(plex, "POST", "/downloadQueue")
    q = _first(mc.get("DownloadQueue")).get("id")
    if st != 200 or q is None:
        out["error"] = f"no download queue (HTTP {st})"
        return out
    key, sid = f"/library/metadata/{rk}", uuid.uuid4().hex
    p = dict(DQ_PARAMS, **(params or {}))
    p.update(keys=key, path=key, session=sid, transcodeSessionId=sid)
    st, mc = _dq(plex, "POST", f"/downloadQueue/{q}/add", p)
    added = mc.get("AddedQueueItems") or []
    item = next((a.get("id") for a in added if a.get("key") == key), _first(added).get("id"))
    if st != 200 or item is None:
        out["error"] = f"the item was not added (HTTP {st})"
        return out
    try:
        said, said_at = "", 0.0
        while time.time() < end:
            st, mc = _dq(plex, "GET", f"/downloadQueue/{q}/items/{item}")
            it = _first(mc.get("DownloadQueueItem"))
            out.update(status=it.get("status") or "", error=it.get("error") or "",
                       decision=_first(it.get("DecisionResult")) or out["decision"],
                       transcode=_first(it.get("TranscodeSession")) or out["transcode"])
            if log and (out["status"] != said or time.time() - said_at >= 60):
                tc = out["transcode"]
                log(f"queue item {out['status'] or 'HTTP ' + str(st)} after {time.time() - t0:.0f}s"
                    + (f", converted {float(tc.get('progress') or 0):.0f}% at {tc.get('speed', '?')}x" if tc else ""))
                said, said_at = out["status"], time.time()
            if out["status"] in ("available", "error", "expired"):
                break
            time.sleep(poll_s)
        if out["status"] == "available":
            n, sha, gap, resumes, err = fetch_resuming(plex.base, plex.token, f"/downloadQueue/{q}/item/{item}/media", 0,
                                                       max(60.0, end - time.time()), read_timeout_s, DQ_CLIENT, sink)
            out.update(n=n, sha=sha, gap=gap, resumes=resumes, fetch_err=err)
    finally:
        _dq(plex, "DELETE", f"/downloadQueue/{q}/items/{item}")
        out["secs"] = int(time.time() - t0)
    return out


def _duration_s(path):
    """Length of a media file in seconds by ffprobe; 0 when it cannot tell."""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                           capture_output=True, text=True, timeout=300)
        return float(r.stdout.strip() or 0)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0.0


def lt_runs(env):
    """The converted downloads LT makes at once: [{"id", "label", "params"}], or a reason string when the
    settings are wrong. E2E_LT_RUNS is a JSON list of {"id": row, "profile": a DQ_PROFILES name} or
    {"id": row, "label": name, "params": {setting: value}}; unset, it is one download of E2E_LT_ID (then
    E2E_L_ID) with E2E_LT_PROFILE (default 720p-4M)."""
    raw = env.get("E2E_LT_RUNS")
    if raw:
        try:
            runs = json.loads(raw)
        except ValueError:
            return "E2E_LT_RUNS is not JSON"
    else:
        runs = [{"id": env.get("E2E_LT_ID") or env.get("E2E_L_ID") or "", "profile": env.get("E2E_LT_PROFILE") or "720p-4M"}]
    if not isinstance(runs, list) or not runs:
        return "E2E_LT_RUNS is not a non-empty list"
    out, labels = [], set()
    for r in runs:
        if not isinstance(r, dict):
            return "an E2E_LT_RUNS entry is not an object"
        prof = r.get("profile")
        if prof is not None and prof not in DQ_PROFILES:
            return f"unknown profile {str(prof)[:30]} (known: {', '.join(DQ_PROFILES)})"
        params = DQ_PROFILES[prof] if prof is not None else r.get("params")
        label = str(r.get("label") or prof or "")
        if not isinstance(params, dict) or not label or not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", label):
            return "each entry needs a known profile, or params (an object) and a label (letters, digits, . _ -)"
        if label in labels:
            return f"label {label} is used twice"
        labels.add(label)
        out.append({"id": str(r.get("id") or ""), "label": label, "params": {str(k): str(v) for k, v in params.items()}})
    return out


def sample_stretch(plex, key, lo, hi, stop, blocks, errors, ready, step=MIB, pause=1.0):
    """Read [lo, hi) of a part through the server (`key`, the part's path) in `step` blocks, pass after pass
    from the time ready() is true until `stop` is set. The server is a player to tierfs, so it gets what a
    converting or playing server gets: the bytes the promote and the live stitch wrote. (A process of ours
    reading the library file is an unlisted reader, served from the remote: the old release's bytes, which
    the test-dead stretch only pretends are gone, so it could never match the rebuilt file.) It starts once the
    rebuild has (ready): reading the stretch earlier would ask tierfs for it ahead of the conversions.
    blocks[offset] collects the sha256 of every whole read of that block; errors, the reads that failed."""
    while not stop.is_set() and not ready():
        stop.wait(5)
    while not stop.is_set():
        for off in range(lo, hi, step):
            if stop.is_set():
                return
            n, out = min(step, hi - off), {}
            _range_read(plex, key, off, n, out, "e2e-harness-sampler")
            if out.get("status") == 206 and out.get("n") == n:
                blocks.setdefault(off, []).append(out["sha"])
            else:
                errors.append(f"{out.get('error') or out.get('status')} ({out.get('n')} of {n} bytes) at {off}")
        stop.wait(pause)


def torn_blocks(row, blocks, hi, step=MIB):
    """The offsets whose served bytes (any read) differ from the same block of the whole file now (the rebuilt
    bytes): a read that got the dead stretch's old bytes, zeros or a torn seam shows here. None when the file
    on disk is not there to compare with."""
    out = []
    for off, shas in sorted(blocks.items()):
        want = _local_sha(row, off, min(step, hi - off))
        if want is None:
            return None
        if any(s != want for s in shas):
            out.append(off)
    return out


def sc_lt():
    """LT: the app's converted downloads (Plex converts the movie to a smaller file first, then the app fetches
    that) of rows with a lost stretch (the test-dead file lists it, as for L), with no player, several at once.
    Each conversion reads the file through tierfs as fast as it can encode, the promote meets the stretch, and
    the live stitch must rebuild it while the conversions wait. Pass, for each download: the server converts it
    (not the original) within E2E_LT_BUDGET_S (default 3000, for all of them together), the whole result comes,
    its length matches the movie's and a full decode of the stretch in it is clean; for each row:
    live_rebuild_started was raised, live_rebuild_failed was not, and the row is whole after.
    Env: E2E_LT_RUNS (see lt_runs; default one 720p-4M download of E2E_LT_ID, then E2E_L_ID, then the try row),
    E2E_LT_DIR (where results are put; default /state/sync-test; removed after unless E2E_LT_KEEP=1),
    E2E_LT_READ_TIMEOUT_S (default 120), E2E_L_WHOLE_S (default 2400)."""
    scn = "LT"
    plex = Plex()
    runs = lt_runs(os.environ)
    if not check(scn, isinstance(runs, list), f"the download settings are right ({runs if isinstance(runs, str) else 'ok'})"):
        return
    for r in runs:
        r["id"] = r["id"] or try_id()
    rows = {}
    for id in dict.fromkeys(r["id"] for r in runs):
        row = row_of(id) if id else None
        if not check(scn, bool(row) and row["state"] == "offloaded",
                     f"row {id[:8]} is offloaded (state {row['state'] if row else 'not found'})"):
            return
        lo, hi = _dead_span(id)
        md, size = _meta(plex, row.get("rating_key")), _int(row["size"])
        dur_s = _int(md.get("duration")) / 1000
        if not check(scn, hi > lo, f"the test-dead file lists a lost stretch for row {id[:8]}") or not check(
                scn, _part(md, size) is not None and dur_s > 0, f"Plex has a part of row {id[:8]}'s size and a duration"):
            return
        rows[id] = {"row": row, "dur_s": dur_s, "from_s": _ms_at(md, row, lo) / 1000, "to_s": _ms_at(md, row, hi) / 1000,
                    "mib": (hi - lo) >> 20, "key": _part(md, size)["key"], "size": size}
    d = os.environ.get("E2E_LT_DIR") or "/state/sync-test"
    os.makedirs(d, exist_ok=True)
    need = 0
    for r in runs:
        rw = rows[r["id"]]
        kbps = _int(r["params"].get("maxVideoBitrate") or DQ_PARAMS["maxVideoBitrate"]) + 640
        need += int(min(rw["dur_s"] * kbps * 1000 / 8, _int(rw["row"]["size"])) * 1.3)
    st = os.statvfs(d)
    if not check(scn, st.f_bavail * st.f_frsize > need,
                 f"room for the results ({(st.f_bavail * st.f_frsize) >> 30} GiB free, about {need >> 30} GiB needed)"):
        return
    budget = _int(os.environ.get("E2E_LT_BUDGET_S"), 3000)
    rto = _int(os.environ.get("E2E_LT_READ_TIMEOUT_S"), 120)
    for id, rw in rows.items():
        say("INFO", scn, f"row {id[:8]}: a {rw['dur_s'] / 60:.0f} min movie with a lost stretch {rw['from_s']:.0f}s to "
            f"{rw['to_s']:.0f}s ({rw['mib']} MiB); downloads: "
            f"{', '.join(r['label'] for r in runs if r['id'] == id)}")
    say("INFO", scn, f"{len(runs)} converted download(s) at once; budget {budget}s")
    t0, ev0 = time.time(), events_size()

    def one(r):
        r["path"] = os.path.join(d, f"e2e-lt-{r['id'][:8]}-{r['label']}.part")
        try:
            with open(r["path"], "wb") as f:
                r["res"] = convert_download(plex, rows[r["id"]]["row"].get("rating_key"), f, budget, r["params"],
                                            read_timeout_s=rto, log=lambda t: say("INFO", scn, f"[{r['label']}] {t}"))
        except Exception as e:  # noqa: BLE001 - one download's crash is that download's failure, not the run's
            r["res"] = {"status": "", "error": f"crashed: {type(e).__name__}: {str(e)[:120]}", "decision": {},
                        "transcode": {}, "n": 0, "fetch_err": "", "resumes": 0, "secs": int(time.time() - t0)}

    threads = [threading.Thread(target=one, args=(r,), daemon=True) for r in runs]
    # a re-encoded result decodes clean whatever the transcoder read, so the bytes tierfs serves a player for
    # each stretch, and 8 MiB each side (a rebuild that rewrote bytes a player already had would tear there),
    # are sampled beside the conversions and compared with the rebuilt file afterwards
    halt = threading.Event()

    def started(id):
        return lambda: any(str(j.get("id") or "")[:8] == id[:8] and (j.get("kind") or j.get("type")) ==
                           "live_rebuild_started" for j in alerts_since(t0))

    for id, rw in rows.items():
        lo, hi = _dead_span(id)
        lo, hi = max(0, lo - 8 * MIB), min(rw["size"], hi + 8 * MIB)
        rw.update(hi=hi, blocks={}, errors=[])
        rw["sampler"] = threading.Thread(target=sample_stretch, args=(plex, rw["key"], lo, hi, halt, rw["blocks"],
                                                                     rw["errors"], started(id)), daemon=True)
    for t in threads + [rw["sampler"] for rw in rows.values()]:
        t.start()
    for t in threads:
        t.join(budget + 600)
    halt.set()
    for rw in rows.values():
        rw["sampler"].join(30)
    try:
        for r in runs:
            lab, res, rw = r["label"], r.get("res"), rows[r["id"]]
            if not check(scn, res is not None, f"[{lab}] the download finished within the budget"):
                continue
            dr, tc = res["decision"], res["transcode"]
            say("INFO", scn, f"[{lab}] decision: direct play {dr.get('directPlayDecisionCode', '?')} "
                f"({str(dr.get('directPlayDecisionText', ''))[:80]}), transcode {dr.get('transcodeDecisionCode', '?')}; "
                f"video {tc.get('videoDecision', '?')}, audio {tc.get('audioDecision', '?')}, container "
                f"{tc.get('container', '?')}, hardware {tc.get('transcodeHwRequested', '?')}")
            check(scn, res["status"] == "available", f"[{lab}] the server converted it in {res['secs']}s (last status "
                  f"{res['status'] or '?'}{'; error ' + str(res['error'])[:120] if res['error'] else ''})")
            check(scn, str(dr.get("directPlayDecisionCode", "")) != "1000",
                  f"[{lab}] the server converted the file rather than handing over the original")
            check(scn, res["n"] > 0 and not res["fetch_err"], f"[{lab}] fetched the result: {res['n'] >> 20} MiB "
                  f"({res['resumes']} resume(s){'; last error ' + res['fetch_err'] if res['fetch_err'] else ''})")
            if res["n"]:
                got = _duration_s(r["path"])
                check(scn, abs(got - rw["dur_s"]) <= max(5.0, rw["dur_s"] * 0.01),
                      f"[{lab}] the result is as long as the movie ({got:.0f}s against {rw['dur_s']:.0f}s)")
                a, b = rw["from_s"] - 20, rw["to_s"] + 20
                nerr, first = _decode_errors(r["path"], a, b - a)
                check(scn, nerr == 0, f"[{lab}] a full decode of the stretch in the result ({a:.0f}s to {b:.0f}s) is clean "
                      f"({'not run: ' + first if nerr is None else str(nerr) + ' error line(s)'}{': ' + first if nerr else ''})")
    finally:
        if os.environ.get("E2E_LT_KEEP") != "1":
            for r in runs:
                try:
                    os.unlink(r.get("path") or "")
                except OSError:
                    pass
    al = alerts_since(t0)
    _test_over(*rows)
    whole_by = time.time() + _int(os.environ.get("E2E_L_WHOLE_S"), 2400)
    for id in rows:
        mine = [str(j.get("kind") or j.get("type") or "") for j in al if str(j.get("id") or "")[:8] == id[:8]]
        check(scn, "live_rebuild_started" in mine, f"row {id[:8]}: the live_rebuild_started alert was raised "
              f"(its alerts: {sorted(set(mine)) or 'none'})")
        check(scn, "live_rebuild_failed" not in mine, f"row {id[:8]}: no live_rebuild_failed alert")
        r = row_of(id)
        while r and r["state"] != "whole" and time.time() < whole_by:
            time.sleep(15)
            r = row_of(id)
        check(scn, bool(r) and r["state"] == "whole", f"row {id[:8]} is whole again (state {r['state'] if r else '?'}, "
              f"{time.time() - t0:.0f}s after the start)")
        rw = rows[id]
        bad = torn_blocks(r, rw["blocks"], rw["hi"]) if r else None
        check(scn, bool(rw["blocks"]) and bad is not None and not bad,
              f"row {id[:8]}: the bytes the server got for the lost stretch and 8 MiB each side while the conversions "
              f"ran ({len(rw['blocks'])} "
              f"block(s) read, {len(rw['errors'])} failed read(s)) equal the rebuilt file"
              f"{'; differing blocks at MiB ' + str([o >> 20 for o in bad[:5]]) if bad else ''}"
              f"{'; no block was read or the file on disk is not there to compare' if not rw['blocks'] or bad is None else ''}")
        _end(scn, id, t0, ev0)


# ---- S: seek ----------------------------------------------------------------------------------

def _seek(scn, plex, rk, ms, label, timeout):
    st = player_cmd(plex, "/player/playback/seekTo", {"offset": int(ms), "type": "video"})
    if not check(scn, st == 200, f"{label}: seekTo accepted by the player (HTTP {st})"):
        return False
    w = wait_advancing(plex, rk, timeout, near_ms=ms)
    cur = my_session(plex)
    return check(scn, w is not None, f"{label}: the play goes on at the new position "
                 + (f"after {int(w)} s" if w is not None else
                    f"NOT within {timeout} s (session {'still there, ' + cur['state'] if cur else 'gone: the player got an error'})"))


def sc_s():
    """S: during a play, seek far past the head, then back to bytes before the first fetch point,
    then back into the head. Each time the player must wait and go on, never error."""
    s = setup("S")
    if not s:
        return
    plex, id, row = s
    if row["state"] not in ("offloaded", "promoting"):
        say("SKIP", "S", f"the try row is {row['state']}; a seek past the head needs it offloaded (re-arm a try row first)")
        return
    rk, head, size = row.get("rating_key"), _int(row.get("head_len")), _int(row["size"])
    md = _meta(plex, rk)
    if not check("S", _int(md.get("duration")) > 0 and size > head + 512 * MIB, "the try row has a duration and a middle of 512 MiB or more"):
        return
    t0, ev0 = time.time(), events_size()
    say("INFO", "S", f"row state at the start: {row['state']}")
    st, _, _ = play(plex, rk, 60_000, server_url())
    if not check("S", st == 200 and wait_session(plex, rk, 120) is not None, f"playing inside the head (playMedia HTTP {st})"):
        return
    far, back = max(int(size * 0.6), head + 256 * MIB), head + 96 * MIB
    _seek("S", plex, rk, _ms_at(md, row, far), "forward into the middle", _wait_s())
    wants = want_offsets(ev0, id)
    if (manifest_of(id) or {}).get("pending"):  # a born row waiting for its hash build reads the middle remote, with no want events
        say("INFO", "S", f"the row's manifest is pending: no want events expected ({len(wants)} seen)")
    elif os.environ.get("TIERFS_EVENTS") and row["state"] == "offloaded":
        check("S", any(o >= head + 128 * MIB for o in wants),
              f"tierfs asked for bytes far past the head, at the seek target ({len(wants)} want events)")
    _seek("S", plex, rk, _ms_at(md, row, back), "backwards, to the middle before the first fetch point", _wait_s())
    if os.environ.get("TIERFS_EVENTS"):
        w2 = want_offsets(ev0, id)
        say("INFO", "S", f"want events after the seek back: {len(w2)} ({len(set(w2))} distinct offsets)")
    _seek("S", plex, rk, 120_000, "backwards into the head (local bytes)", 120)
    _seek("S", plex, rk, _ms_at(md, row, far) + 30_000, "forward again to the first target", _wait_s())
    _end("S", id, t0, ev0)


# ---- Z: long pause ----------------------------------------------------------------------------

def sc_z():
    """Z: pause a play for longer than the timeouts on the way (the stream slot wait, the watched
    window of 600 s, the 900 s after which a want or a waiting read is given up), then resume. The
    play must go on from where it stopped. Plex itself drops the session record of a paused play after
    about 3 minutes while the player stays alive, so that is reported, not failed."""
    s = setup("Z")
    if not s:
        return
    plex, id, row = s
    rk, pause_s = row.get("rating_key"), _int(os.environ.get("E2E_PAUSE_S"), 960)
    t0, ev0 = time.time(), events_size()
    if not _begin("Z", plex, row):
        return
    try:
        if not check("Z", wait_advancing(plex, rk, _wait_s()) is not None, "the play advances before the pause"):
            return
        st = player_cmd(plex, "/player/playback/pause", {"type": "video"})
        tp = time.time()
        time.sleep(6)
        a = my_session(plex)
        check("Z", st == 200 and a is not None and a["state"] == "paused", f"paused through the proxy (HTTP {st}, session "
              f"{a['state'] if a else 'gone'})")
        if not a:
            return
        dropped = None
        while time.time() - tp < pause_s:
            time.sleep(min(30, max(1, pause_s - (time.time() - tp))))
            if dropped is None and my_session(plex) is None:
                dropped = int(time.time() - tp)
        say("INFO", "Z", "Plex's session record of the paused play: " + (f"dropped by Plex after about {dropped} s" if dropped else f"still there after {pause_s} s"))
        alive = player_cmd(plex, "/player/timeline/poll", {"wait": 0})
        check("Z", alive == 200 and player_client(plex) is not None, f"the player still answers after {pause_s} s of pause (timeline HTTP {alive}) and is listed")
        ev = tail_events(ev0, id) or {}
        say("INFO", "Z", f"during the pause: row state {row_of(id)['state']}, slot timeouts {ev.get('slot_timeout', 0)}, want events {ev.get('want', 0)}")
        st = player_cmd(plex, "/player/playback/play", {"type": "video"})
        w = wait_advancing(plex, rk, _wait_s())
        c = my_session(plex)
        check("Z", st == 200 and w is not None, f"resume: the play goes on (HTTP {st}, "
              + (f"after {int(w)} s)" if w is not None else f"NOT within {_wait_s()} s; session {'there' if c else 'gone'})"))
        if c and w is not None:
            check("Z", a["vo"] - 5000 <= c["vo"] <= a["vo"] + (w + 30) * 1000,
                  f"it resumed where it stopped ({a['vo'] // 1000}s -> {c['vo'] // 1000}s), not from the start")
    finally:
        cur = my_session(plex)
        if cur and cur["state"] == "paused":
            player_cmd(plex, "/player/playback/play", {"type": "video"})
    _end("Z", id, t0, ev0)


# ---- M: two streams at once -------------------------------------------------------------------

def _range_read(plex, key, start, length, out, client, session=None):
    """Read `length` bytes at `start` of a part through the server, the request a second direct-play
    client makes (`session`: its session id, else the client id). Fills `out`: status, n, sha, zero (1 MiB blocks of only zeros), secs, error."""
    u = urllib.parse.urlparse(plex.base)
    t0, h, n, zero = time.time(), hashlib.sha256(), 0, 0
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=_wait_s())
    try:
        conn.request("GET", key, headers={"X-Plex-Token": plex.token, "X-Plex-Client-Identifier": client,
                                          "X-Plex-Session-Identifier": session or client, "Range": f"bytes={start}-{start + length - 1}"})
        r = conn.getresponse()
        out["status"] = r.status
        while r.status in (200, 206) and n < length:
            b = r.read(min(MIB, length - n))
            if not b:
                break
            zero += 0 if any(b) else 1
            h.update(b)
            n += len(b)
            if out.get("buf") is not None:  # the caller wants the bytes too (a small read: the index)
                out["buf"] += b
    except (OSError, http.client.HTTPException) as e:
        out["error"] = type(e).__name__
    finally:
        conn.close()
        out.update(n=n, sha=h.hexdigest(), zero=zero, secs=int(time.time() - t0))


def _local_sha(row, start, length):
    """SHA-256 of the same range of the library file once the row is whole again, else None."""
    lp = row.get("lib_path") or ""
    if row["state"] != "whole" or not os.path.isfile(lp) or os.path.islink(lp):
        return None
    h, n = hashlib.sha256(), 0
    with open(lp, "rb") as f:
        f.seek(start)
        while n < length:
            b = f.read(min(MIB, length - n))
            if not b:
                break
            h.update(b)
            n += len(b)
    return h.hexdigest()


def sc_m():
    """M: two streams at once. The real player plays the try row while a second client reads another
    part of the same file through the server. With E2E_SECOND_ROLE, a second file is read as well."""
    s = setup("M")
    if not s:
        return
    plex, id, row = s
    rk, size, head = row.get("rating_key"), _int(row["size"]), _int(row.get("head_len"))
    part = _part(_meta(plex, rk), size)
    if not check("M", part is not None, "Plex has a part of the row's size for the try row"):
        return
    length = min(_int(os.environ.get("E2E_SECOND_MB"), 64) * MIB, size // 4)
    start = max(int(size * 0.4), head) // MIB * MIB
    t0, ev0 = time.time(), events_size()
    if not _begin("M", plex, row):
        return
    time.sleep(12)  # the session record lags the start; read the offset after it settles
    a = my_session(plex)
    jobs = [("same file", id, part["key"], start, {})]
    other = (os.environ.get("E2E_SECOND_ROLE") or "").strip()
    try:
        pick = json.load(open("/state/sync-test/pick.json"))
    except (OSError, ValueError):
        pick = {}
    orow = row_of((pick.get(other) or {}).get("id", "")) if other and isinstance(pick.get(other), dict) else None
    if orow and orow["id"] != id and orow["state"] == "offloaded" and orow.get("rating_key"):
        opart = _part(_meta(plex, orow["rating_key"]), _int(orow["size"]))
        if opart:
            jobs.append(("second file", orow["id"], opart["key"], _int(orow.get("head_len")) // MIB * MIB, {}))
    if len(jobs) == 1:
        say("SKIP", "M", "two different files: no second offloaded test row was named (E2E_SECOND_ROLE); the allowlist "
            "holds one try row, and a read makes the second row whole as well")
    threads = [threading.Thread(target=_range_read, args=(plex, key, off, length, out, f"e2e-harness-second-{i}"), daemon=True)
               for i, (_, _, key, off, out) in enumerate(jobs)]
    for t in threads:
        t.start()
    samples = moved = 0
    while any(t.is_alive() for t in threads) and time.time() - t0 < _wait_s() + 120:
        _, _, adv = advancing(plex, rk, gap=10)
        samples += 1
        moved += 1 if adv else 0
    for t in threads:
        t.join(30)
    b = my_session(plex)
    for label, oid, _, off, out in jobs:
        check("M", out.get("status") in (200, 206) and out.get("n") == length and not out.get("error"),
              f"{label}: the second stream got {out.get('n', 0) // MIB} of {length // MIB} MiB in {out.get('secs')} s "
              f"(HTTP {out.get('status')}, error {out.get('error') or 'none'})")
        check("M", out.get("zero", 0) == 0, f"{label}: no zero-filled block in what it got ({out.get('zero', 0)} of 1 MiB blocks)")
        want = _local_sha(row_of(oid), off, length)
        if want is None:
            say("INFO", "M", f"{label}: not compared with the local file (the row is {row_of(oid)['state']})")
        else:
            check("M", want == out.get("sha"), f"{label}: the bytes equal the same range of the local file")
        detail(f"M: {label} id={oid} offset={off} length={length}")
    check("M", a is not None and b is not None and b["rk"] == str(rk) and b["vo"] > a["vo"],
          f"the player's own stream went on meanwhile (advancing in {moved} of {samples} samples, "
          f"{((b['vo'] - a['vo']) // 1000) if a and b else 0} s of film in {int(time.time() - t0)} s)")
    check("M", wait_advancing(plex, rk, 120) is not None, "the player still advances after the second stream ended")
    _end("M", id, t0, ev0)


# ---- K: audio and subtitle tracks -------------------------------------------------------------

def _streams(plex, rk):
    part = _part(_meta(plex, rk)) or {}
    st = part.get("Stream") or []
    return part.get("id"), [x for x in st if _int(x.get("streamType")) == 2], [x for x in st if _int(x.get("streamType")) == 3]


def _selected(streams):
    return next((str(x.get("id")) for x in streams if x.get("selected")), "0")


def _pick_stream(scn, plex, rk, param, sid, label, kind):
    st = player_cmd(plex, "/player/playback/setStreams", {param: sid, "type": "video"})
    ok = check(scn, st == 200, f"{label}: setStreams accepted by the player (HTTP {st})")
    if not ok:
        return
    pid = (_part(_meta(plex, rk)) or {}).get("id")
    s0 = time.time()
    now = ""
    while time.time() - s0 < 12 and now != str(sid):  # does the server see it from the player alone?
        time.sleep(3)
        _, au, su = _streams(plex, rk)
        now = _selected(au if kind == 2 else su)
    say("INFO", scn, f"{label}: the server shows the new track from the player's command alone: {now == str(sid)}")
    if now != str(sid) and pid:
        st2, _ = plex.call("PUT", f"/library/parts/{pid}", {param: sid, "allParts": 1})
        time.sleep(3)
        _, au, su = _streams(plex, rk)
        now = _selected(au if kind == 2 else su)
        say("INFO", scn, f"{label}: the part update a Plex client sends (HTTP {st2})")
    check(scn, now == str(sid), f"{label}: the server shows the new track as selected")
    check(scn, wait_advancing(plex, rk, _wait_s()) is not None, f"{label}: the play goes on after the change")


def sc_k():
    """K: switch the audio track and turn on a subtitle (embedded, and external when a sidecar file
    exists) during a play. Changes the selected tracks of the try item for the token's account; the
    selection it found is put back at the end."""
    s = setup("K")
    if not s:
        return
    plex, id, row = s
    rk = row.get("rating_key")
    pid, audio, subs = _streams(plex, rk)
    a0, s0 = _selected(audio), _selected(subs)
    emb = [x for x in subs if x.get("index") is not None]
    ext = [x for x in subs if x.get("index") is None and x.get("key")]
    say("INFO", "K", f"tracks: audio {len(audio)}, embedded subtitles {len(emb)}, external subtitles {len(ext)}")
    if len(audio) < 2 and not subs:
        say("SKIP", "K", "the try item has one audio track and no subtitle; nothing to switch (no track is made up)")
        return
    t0, ev0 = time.time(), events_size()
    if not _begin("K", plex, row):
        return
    try:
        if len(audio) >= 2:
            other = next(str(x.get("id")) for x in audio if str(x.get("id")) != a0)
            _pick_stream("K", plex, rk, "audioStreamID", other, "audio track", 2)
        else:
            say("SKIP", "K", "audio switch: the try item has one audio track")
        if emb:
            _pick_stream("K", plex, rk, "subtitleStreamID", str(emb[0].get("id")), "embedded subtitle", 3)
        else:
            say("SKIP", "K", "embedded subtitle: the try item has none")
        if ext:
            _pick_stream("K", plex, rk, "subtitleStreamID", str(ext[0].get("id")), "external subtitle", 3)
        else:
            say("SKIP", "K", "external subtitle: no sidecar file exists for the try item")
    finally:
        back = {"subtitleStreamID": s0}  # 0 turns subtitles off; an audio id of 0 is never sent
        if a0 != "0":
            back["audioStreamID"] = a0
        if my_session(plex):
            player_cmd(plex, "/player/playback/setStreams", dict(back, type="video"))
        if pid:
            plex.call("PUT", f"/library/parts/{pid}", dict(back, allParts=1))
        time.sleep(3)
        _, au, su = _streams(plex, rk)
        check("K", _selected(au) == a0 and _selected(su) == s0, "the track selection found at the start is back")
    _end("K", id, t0, ev0)


# ---- W: the demote window during a play -------------------------------------------------------

def sc_w():
    """W: while a watched file is fetched for a play, the runner starts no demote. Read-only. It
    exercises the hold only inside the demote window with a demote pending; it says which it met."""
    s = setup("W")
    if not s:
        return
    plex, id, row = s
    rk = row.get("rating_key")
    if health() is None:
        say("SKIP", "W", "the runner's /healthz does not answer from here")
        return
    t0, ev0 = time.time(), events_size()
    cur = my_session(plex)
    attach_end = time.time() + _int(os.environ.get("E2E_ATTACH_S"), 0)
    while not (cur and cur["rk"] == str(rk)) and time.time() < attach_end:
        time.sleep(5)  # another scenario (S, started beside this one) begins the play; W only watches the runner
        cur = my_session(plex)
    if not (cur and cur["rk"] == str(rk)) and not _begin("W", plex, row):
        return
    seen = {"promoting": 0, "blocked": 0, "window": 0, "planned": 0, "samples": 0}
    reasons = set()
    end = time.time() + _int(os.environ.get("E2E_WINDOW_S"), 120)
    while time.time() < end:
        h, st = health(), row_of(id)["state"]
        if not h:
            time.sleep(10)
            continue
        c = h.get("counts") or {}
        block = str(c.get("demote_blocked") or "")
        seen["samples"] += 1
        if st == "promoting" or _int(c.get("promotes_running")):
            seen["promoting"] += 1
            seen["blocked"] += 1 if block else 0
        seen["window"] += 0 if block.startswith("outside the demote window") else 1
        seen["planned"] = max(seen["planned"], _int(c.get("demotes_planned")))
        reasons.add(block.split(" (")[0] or "none")
        time.sleep(10)
    started = dbro().execute("select count(*) from events where kind='offload_start' and ts>=?", (t0,)).fetchone()[0]
    say("INFO", "W", f"{seen['samples']} samples: a fetch running in {seen['promoting']}, inside the demote window in "
        f"{seen['window']}, demotes planned at most {seen['planned']}; demotes blocked by: {sorted(reasons)}")
    if not seen["promoting"]:
        say("SKIP", "W", f"no fetch of a watched file was running (the try row is {row_of(id)['state']})")
    else:
        check("W", started == 0, f"no demote started while the watched file was fetched ({started} offload_start events)")
        say("INFO", "W", f"the runner's last pass reported demotes as blocked in {seen['blocked']} of {seen['promoting']} "
            "samples taken during the fetch (the count is one pass old)")
        if not seen["window"] or not seen["planned"]:
            say("SKIP", "W", "the hold inside the window was not exercised: "
                + ("the run was outside the demote window" if not seen["window"] else "no demote was pending"))
    check("W", wait_advancing(plex, rk, _wait_s()) is not None, "the play advances")
    _end("W", id, t0, ev0)


# ---- P: Plex's own tasks ----------------------------------------------------------------------

def _quiet_reads(scn, id, t0, ev0, label):
    """A background reader may read the head, or the middle from the remote, and must never ask
    for the whole file: no want event, no promote, the row stays offloaded."""
    ev = tail_events(ev0, id)
    if ev is None:
        say("INFO", scn, f"{label}: no tierfs events file visible here; reads not counted")
    else:
        say("INFO", scn, f"{label}: the file was opened {ev.get('open', 0)} time(s); reads from the remote in "
            f"{ev.get('remote_read', 0)} of them (0 = only the local head and tail were read)")
        check(scn, ev.get("want", 0) == 0, f"{label}: no reader asked for the whole file ({ev.get('want', 0)} want events)")
    kinds = event_kinds(id, t0)
    check(scn, row_of(id)["state"] == "offloaded" and "promote_start" not in kinds,
          f"{label}: the row is still offloaded and no promote started (state {row_of(id)['state']})")


def sc_p():
    """P: Plex's own tasks on the offloaded try row: media analysis of the item, then a scan of its
    folder. Neither may fetch the whole file. Intro, credit and thumbnail runs have no per-item
    trigger; P only reports whether the item already carries their results."""
    s = setup("P", need_player=False)
    if not s:
        return
    plex, id, row = s
    if row["state"] != "offloaded":
        say("SKIP", "P", f"the try row is {row['state']}, not offloaded (re-arm a try row first)")
        return
    rk, size = row.get("rating_key"), _int(row["size"])
    md = _meta(plex, rk, includeMarkers=1)
    part = _part(md, size)
    if not check("P", part is not None, "Plex has a part of the row's size for the try row"):
        return
    say("INFO", "P", f"results the item already carries: markers {len(md.get('Marker') or [])}, "
        f"preview thumbnails {'yes' if part.get('indexes') else 'no'}")
    t0, ev0 = time.time(), events_size()
    st, _ = plex.call("PUT", f"/library/metadata/{rk}/analyze", timeout=60)
    check("P", st == 200, f"analysis of the item asked for (HTTP {st})")
    end, seen = time.time() + 180, None
    while time.time() < end:
        time.sleep(10)
        ev = tail_events(ev0, id) or {}
        if ev.get("close", 0) and ev == seen:
            break
        seen = ev
    _quiet_reads("P", id, t0, ev0, "analysis")
    t1, ev1 = time.time(), events_size()
    sec, folder = md.get("librarySectionID"), os.path.dirname(part.get("file") or "")
    st, _ = plex.call("GET", f"/library/sections/{sec}/refresh", {"path": folder}, timeout=60)
    check("P", st == 200, f"scan of the item's folder asked for (HTTP {st})")
    end = time.time() + 300
    time.sleep(15)
    while time.time() < end:
        d = next((x for x in plex.mc("/library/sections").get("Directory") or [] if str(x.get("key")) == str(sec)), {})
        if not d.get("refreshing"):
            break
        time.sleep(10)
    time.sleep(20)
    _quiet_reads("P", id, t1, ev1, "folder scan")
    md2 = _meta(plex, rk)
    check("P", _part(md2, size) is not None and not md2.get("deletedAt"),
          "after the scan Plex still lists the item under the same key with the same part")
    say("INFO", "P", f"alerts during the run: {alert_kinds_since(t0) or 'none'}")


# ---- R: arr refresh and rescan ----------------------------------------------------------------

def _arr_file(c, mid):
    f = (c.get(f"/api/v3/movie/{mid}") or {}).get("movieFile") or {}
    return f.get("id"), f.get("path"), _int(f.get("size"))


def _arr_command(c, body, timeout=240):
    """Run one arr command to its end. The final status, or the error's name."""
    try:
        cid = (c.post("/api/v3/command", body) or {}).get("id")
        end, status = time.time() + timeout, "queued"
        while cid and time.time() < end:
            status = str((c.get(f"/api/v3/command/{cid}") or {}).get("status") or "")
            if status in ("completed", "failed", "aborted", "cancelled", "orphaned"):
                break
            time.sleep(5)
        return status if cid else "no command id"
    except Exception as e:
        return type(e).__name__


def sc_r():
    """R: the arr that holds the offloaded try row refreshes and rescans it (what it does on its own
    every day). It must still see its file, and must not pull the whole file or replace the link.
    Changes nothing on disk; there is nothing to put back. Rename, delete and upgrade are not run
    here: see the README for why and for the written plan."""
    s = setup("R", need_player=False)
    if not s:
        return
    plex, id, row = s
    if row["state"] != "offloaded":
        say("SKIP", "R", f"the try row is {row['state']}, not offloaded (re-arm a try row first)")
        return
    mods = _offload_mods()
    if not mods:
        say("SKIP", "R", "the runner's modules are not importable here")
        return
    paths, register, redownload = mods
    e = os.environ
    try:
        radarrs, sonarrs = register.clients_from_env()
        arrs = redownload.Arrs(radarrs, sonarrs, paths.parse_path_map(e.get("TIERING_ARR_PATH_MAP")),
                               paths.parse_path_map(e.get("TIERING_PATH_MAP")))
        hit = arrs.find(row["lib_path"])
    except Exception as ex:
        say("FAIL", "R", f"the arr could not be read ({type(ex).__name__})")
        return
    if not hit or hit.get("kind") != "radarr":
        say("SKIP", "R", "no Radarr movie holds the try row's file")
        return
    c, mid = arrs.radarrs[hit["client"]], hit["ids"][0]
    t0, ev0 = time.time(), events_size()
    before = _arr_file(c, mid)
    check("R", before[2] == _int(row["size"]), "before: the arr lists the file at the row's full size")
    status = _arr_command(c, {"name": "RefreshMovie", "movieIds": [mid]})
    check("R", status == "completed", f"RefreshMovie ended: {status}")
    status = _arr_command(c, {"name": "RescanMovie", "movieId": mid})
    check("R", status == "completed", f"RescanMovie ended: {status}")
    time.sleep(45)
    try:
        after = _arr_file(c, mid)
    except Exception as ex:
        after = (None, type(ex).__name__, 0)
    check("R", after == before and after[0] is not None, "after: the arr holds the same file record, path and size")
    detail(f"R: movie id {mid} file ids {before[0]} -> {after[0]}")
    link = _link_state(row_of(id), mods)
    check("R", link == "ours", f"the library path is still the row's own link ({link})")
    _quiet_reads("R", id, t0, ev0, "refresh and rescan")
    kinds = event_kinds(id, t0)
    check("R", not [k for k in kinds if k in ("l_replaced", "failed")],
          f"no l_replaced or failed event (events: {sorted(set(kinds)) or 'none'}); alerts: {alert_kinds_since(t0) or 'none'}")


# ---- audit: nothing left dangling -------------------------------------------------------------

def sc_audit():
    """audit: every row that is not whole has its link, stub and manifest, and no manifest is
    without a row. Read-only. Run it after any scenario, and after an arr upgrade or delete."""
    mods = _offload_mods()
    try:
        from offload import ops, runner
        cfg = runner.Config.from_env()
    except Exception as ex:
        say("SKIP", "audit", f"the runner's modules are not importable here ({type(ex).__name__})")
        return
    if not mods:
        say("SKIP", "audit", "the runner's modules are not importable here")
        return
    rows = [dict(r) for r in dbro().execute(
        "select id, lib_path, stub_path, state, restore_note, updated_ts from files where state not in ('whole', 'never')")]
    n, bad, moved = {}, {"link missing": [], "link replaced": [], "stub missing": [], "manifest missing": []}, 0
    for r in rows:
        n[r["state"]] = n.get(r["state"], 0) + 1
        if r["state"] not in ("offloaded", "promoting"):
            continue
        found = []
        link = _link_state(r, mods)
        if link != "ours":
            found.append("link " + link)
        if not (r.get("stub_path") and os.path.exists(r["stub_path"])):
            found.append("stub missing")
        if cfg.manifests and not os.path.exists(ops.manifest_path(cfg.manifests, r["id"])):
            found.append("manifest missing")
        if found and (row_of(r["id"]) or {}).get("state") != r["state"]:
            moved += 1  # the runner finished a step on this row while it was looked at
            continue
        for k in found:
            bad[k].append(r["id"])
    say("INFO", "audit", f"rows that are not whole: {n or 'none'}"
        + (f"; {moved} changed state during the audit and were not judged" if moved else ""))
    for k, ids in bad.items():
        check("audit", not ids, f"{k}: {len(ids)} of {n.get('offloaded', 0) + n.get('promoting', 0)} offloaded rows")
        if ids:
            detail(f"audit: {k}: {' '.join(ids[:40])}")
    failed = [r for r in rows if r["state"] == "failed"]
    notes = {}
    for r in failed:
        k = "L replaced" if r.get("restore_note") == "L replaced" else "other" if r.get("restore_note") else "no note"
        notes[k] = notes.get(k, 0) + 1
    say("INFO", "audit", f"failed rows: {len(failed)} {notes or ''} (an arr upgrade leaves 'L replaced'; its stub and "
        f"manifest are removed after {getattr(cfg, 'orphan_grace_days', '?')} days)")
    stray = []
    if cfg.manifests and os.path.isdir(cfg.manifests):
        probe = "0" * 16
        suffix = os.path.basename(ops.manifest_path(cfg.manifests, probe))[len(probe):]
        known = {r["id"] for r in rows}
        stray = [f[:16] for f in os.listdir(cfg.manifests)
                 if suffix and f.endswith(suffix) and len(f) == 16 + len(suffix) and f[:16] not in known]
        check("audit", not stray, f"manifests without a row that needs one: {len(stray)}")
        if stray:
            detail(f"audit: stray manifests: {' '.join(stray[:40])}")
    else:
        say("INFO", "audit", "no manifest folder visible here; stray manifests not counted")


SCEN = {"diag": sc_diag, "up": sc_up, "state": sc_state, "AB": sc_ab, "I": sc_i, "stop": sc_stop, "C": sc_c,
        "D": sc_d, "E": sc_e, "F": sc_f, "G": sc_g, "H": sc_h, "N": sc_n, "fail": sc_fail, "unfail": sc_unfail,
        "T": sc_t, "L": sc_l, "LD": sc_ld, "LT": sc_lt, "S": sc_s, "Z": sc_z, "M": sc_m, "K": sc_k, "W": sc_w, "P": sc_p, "R": sc_r, "audit": sc_audit}


def _load_extras(quiet=False):
    """Register the scenario module parity.py (its scenarios, and the replay of the undos a killed run left). It
    is read from the file E2E_PARITY_FILE names (a job that pipes this file through stdin puts parity.py in the
    container and sets it), else from beside this file. Never fatal; `quiet` when no scenario of it was asked for."""
    try:
        import importlib.util
        path = os.environ.get("E2E_PARITY_FILE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "parity.py")
        spec = importlib.util.spec_from_file_location("parity", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.register(sys.modules[__name__], SCEN)
    except Exception as e:
        if not quiet:
            say("INFO", "parity", f"the parity scenarios could not be loaded ({type(e).__name__})")


def main(argv):
    """Run the scenarios `argv` under the run lock (a second run exits 4 at once, before it replays or runs
    anything). The undos a killed run left are replayed first, whatever is asked for; `pending-undo` lists them and
    `discard-undo <key>...` drops them unreplayed. Exit: 0 all passed, 1 a FAIL, 2 an unknown scenario, 3 an undo
    could not be put back, 4 another run holds the lock, 143 a kill."""
    install_signal_handlers()
    why = take_run_lock()
    if why == "busy":
        emit("BUSY another harness run holds the run lock: nothing was replayed or run")
        return 4
    try:
        if why:
            say("INFO", "lock", "the run lock cannot be taken (no lock file can be opened beside the pending-undo "
                "file): without it no undo record is written or replayed, so no scenario makes a change that needs one")
        return _main(argv)
    finally:
        release_run_lock()


def _main(argv):
    interrupted = None
    _load_extras(quiet=all(n in SCEN for n in argv))
    if argv and argv[0] in UNDO_CMDS:
        return UNDO_CMDS[argv[0]](argv[1:])
    if PRE_RUN is None:
        n = pending_undo_count()
        if n != 0:
            emit(f"RESTORE FAILED: {'unreadable' if n is None else n} undo record(s) left by an earlier run, and the "
                 "parity module that replays them could not be loaded; nothing was run")
            return 3
    else:
        try:
            if not PRE_RUN():
                emit("RESTORE FAILED: an undo left by an earlier run could not be replayed; nothing was run")
                return 3
        except Interrupted as e:
            emit(f"INFO pending-undo run interrupted ({e}) while replaying earlier undos")
            return 143
        except Exception as e:
            say("FAIL", "pending-undo", f"harness error: {type(e).__name__}: {mask_paths(e)[:120]}")
            return 3
    for name in argv or ["state"]:
        if name not in SCEN:
            emit(f"unknown scenario {name}")
            return 2
        try:
            SCEN[name]()
        except SystemExit:
            raise
        except Interrupted as e:  # the scenario's `finally` blocks have run by now
            say("FAIL", name, f"interrupted by {e}: the cleanups ran")
            interrupted = e
            break
        except Exception as e:  # a harness bug must show as a FAIL, not a silent end
            say("FAIL", name, f"harness error: {type(e).__name__}: {mask_paths(e)[:120]}")
    p = sum(1 for k, _ in RESULTS if k == "PASS")
    f = sum(1 for k, _ in RESULTS if k == "FAIL")
    s = sum(1 for k, _ in RESULTS if k == "SKIP")
    emit(f"SUMMARY pass={p} fail={f} skip={s}")
    return 143 if interrupted else (1 if f else 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
