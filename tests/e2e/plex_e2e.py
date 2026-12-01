"""End-to-end scenarios for the Plex Usenet offload, driven through a real Plex player.

Runs INSIDE the tiering container (it has the state DB, the events file and the server token in
its environment; the token is never printed and never leaves the container):

    docker exec -i tiering python3 -I - <scenario> [...] < plex_e2e.py

The player is a headless plex-mpv-shim in claude-sandbox (tests/e2e/player). The server learns of
it through GDM and then proxies remote-control commands to it, exactly as it does for a phone.

Output: lines `PASS|FAIL|SKIP|INFO <scenario> <text>` carry counts and states only. Lines that
start with `DETAIL ` hold ids and are sent to syslog by the job, never to the runner log.

Scenarios: up, AB (A + B), I, stop, C, D, E, F, G, H, state, and the other ways Plex and the arrs use a
file: T (server transcode), S (seek past the head and back), Z (long pause, resume), M (two streams at
once), P (Plex's own analysis and scan), R (arr refresh and rescan), K (audio and subtitle tracks),
W (demotes hold while a watched file is fetched), audit (nothing left dangling).
Environment: PLEX_URL, PLEX_TOKEN (container), TIERING_DB, TIERFS_EVENTS, TIERING_ALERTS (container);
E2E_SERVER_URL (the server address the PLAYER can reach), E2E_PLAYER_ID, E2E_SUBSTITUTE=1 (the
substitute PR is deployed; D to H skip without it), E2E_WAIT_S (longest wait for bytes that are not
local, default 600), E2E_PAUSE_S (pause length in Z, default 960), E2E_SECOND_MB (bytes the second
stream reads in M, default 64), E2E_SECOND_ROLE (a pick.json role whose row M may read as a second file),
E2E_WINDOW_S (how long W samples the runner, default 120), E2E_ATTACH_S (how long W waits for another
scenario's play of the try row before it starts its own, default 0: set it when W runs beside S).
"""
import hashlib
import http.client
import json
import os
import sqlite3
import subprocess
import sys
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


def say(kind, scn, text):
    print(f"{kind} {scn} {text}", flush=True)
    if kind in ("PASS", "FAIL", "SKIP"):
        RESULTS.append((kind, scn))


def detail(text):
    print(f"DETAIL {text}", flush=True)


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


def try_id():
    try:
        return (json.load(open("/state/sync-test/pick.json")).get("try") or {}).get("id", "")
    except (OSError, ValueError):
        return ""


def row_of(id):
    r = dbro().execute("select * from files where id=?", (id,)).fetchone()
    return dict(r) if r else None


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


def alert_kinds_since(ts):
    p = os.environ.get("TIERING_ALERTS", "")
    out = {}
    if not p or not os.path.exists(p):
        return out
    with open(p, "rb") as f:
        f.seek(max(0, os.path.getsize(p) - 2_000_000))
        for ln in f.read().decode("utf-8", "replace").splitlines():
            try:
                j = json.loads(ln)
                t = float(j.get("ts") or 0)
            except (ValueError, TypeError):
                continue
            if t >= ts:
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


# ---- scenarios that need the substitute PR --------------------------------------------------

def _sub_common(scn, need_alt):
    if os.environ.get("E2E_SUBSTITUTE") != "1":
        say("SKIP", scn, "waits for the substitute PR (set E2E_SUBSTITUTE=1 once it is deployed)")
        return None
    s = setup(scn)
    if not s:
        return None
    plex, id, row = s
    if row["state"] != "offloaded":
        say("SKIP", scn, f"the try row is {row['state']}, not offloaded (re-arm a try row first)")
        return None
    if need_alt and not row.get("nzb_path2"):
        say("SKIP", scn, "the try row has no planned alternative (nzb_path2)")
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


def _switch_and_check(scn, plex, id, row, ses, expect_switch=True, extra_env=None):
    before = row_of(id)
    t0 = time.time()
    sizes0 = ses["sizes"]
    rc, out = runner_cmd(["--switch-live", id], extra_env)
    detail(f"{scn}: switch-live exit {rc}: {out[-800:]}")
    s2 = None
    end = time.time() + 120
    while time.time() < end:
        s2 = my_session(plex)
        if s2 and s2["sizes"] != sizes0:
            break
        time.sleep(3)
    after = row_of(id)
    if expect_switch:
        check(scn, s2 is not None and s2["sizes"] != sizes0, "the session shows the new part (size changed)")
        if s2 and s2["sizes"] != sizes0:
            a, b, adv = advancing(plex, row["rating_key"])
            check(scn, adv, f"viewOffset keeps advancing on the substitute ({a['vo'] // 1000}s -> {b['vo'] // 1000}s)")
        sib = [f for f in os.listdir(os.path.dirname(row["lib_path"]))] if os.path.isdir(os.path.dirname(row["lib_path"] or "")) else None
        if sib is not None:
            big = [f for f in sib if os.path.getsize(os.path.join(os.path.dirname(row["lib_path"]), f)) > _int(row["size"]) // 2
                   and os.path.join(os.path.dirname(row["lib_path"]), f) != row["lib_path"]]
            check(scn, not big, f"no full local copy was written beside the library file ({len(big)} large extra files)")
        changed = [k for k in ("nzb_path", "remote_path", "size", "release_name") if before.get(k) != after.get(k)]
        check(scn, bool(changed), f"the row carries the new release (fields changed: {changed})")
    else:
        check(scn, s2 is not None and s2["sizes"] == sizes0, "the player was left alone (same part)")
        al = alert_kinds_since(t0)
        check(scn, bool(al), f"an alert was raised: {al or 'none'}")
        check(scn, not [k for k in event_kinds(id, t0) if k.startswith("restore_done")], "no release was substituted")


def _scn_sub(scn, mode):
    s = _sub_common(scn, need_alt=(mode in ("E", "H")))
    if not s:
        return
    plex, id, row = s
    st, ses, off = _play_near_head_end(plex, row)
    if not check(scn, ses is not None, f"playing near the end of the head (playMedia HTTP {st})"):
        return
    saved = row.get("nzb_path2")
    rc, out = runner_cmd(["--mark-failed", id])
    check(scn, rc == 0, "row marked failed by hand (the state a bad chunk leaves)")
    try:
        if mode == "H":
            check(scn, player_cmd(plex, "/player/playback/pause") == 200, "player paused through the proxy")
            time.sleep(4)
            ses = my_session(plex)
        extra = None
        if mode == "G":
            extra = {"NEWZNAB_INDEXERS": "http://127.0.0.1:9/|none"}  # no indexer answers: no unplanned release
        if mode in ("F", "G"):
            db = sqlite3.connect(os.environ.get("TIERING_DB", "/state/tiering.db"))
            db.execute("update files set nzb_path2=? where id=?", ("/nonexistent/e2e-dead.nzb.gz" if mode == "F" else "", id))
            db.commit()
            db.close()
        _switch_and_check(scn, plex, id, row, ses, expect_switch=(mode != "G"), extra_env=extra)
    finally:
        if mode in ("F", "G") and saved is not None and row_of(id).get("nzb_path2") in ("", "/nonexistent/e2e-dead.nzb.gz"):
            db = sqlite3.connect(os.environ.get("TIERING_DB", "/state/tiering.db"))
            db.execute("update files set nzb_path2=? where id=? and nzb_path2 in ('', '/nonexistent/e2e-dead.nzb.gz')", (saved, id))
            db.commit()
            db.close()
        if row_of(id)["state"] == "failed":
            runner_cmd(["--mark-failed", id, "--undo"])


def sc_d():
    """D: a bad chunk ahead of the play position. The player gets EIO or a stall, never bad bytes; the trigger fires."""
    s = _sub_common("D", need_alt=False)
    if not s:
        return
    plex, id, row = s
    st, ses, off = _play_near_head_end(plex, row)
    if not check("D", ses is not None, f"playing near the end of the head (playMedia HTTP {st})"):
        return
    t0 = time.time()
    runner_cmd(["--mark-failed", id])
    try:
        head = _int(row["head_len"])
        u = urllib.parse.urlparse(plex.base)
        md = (plex.mc(f"/library/metadata/{row['rating_key']}").get("Metadata") or [{}])[0]
        part = next(p for m in md.get("Media") or [] for p in m.get("Part") or [])
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=25)
        got = b""
        try:
            conn.request("GET", part["key"], headers={"X-Plex-Token": plex.token, "Range": f"bytes={head}-{head + (1 << 20) - 1}"})
            r = conn.getresponse()
            got = r.read(1 << 20) if r.status in (200, 206) else b""
            status = r.status
        except (OSError, http.client.HTTPException):
            status = 0
        bad = bool(got) and not any(got)
        check("D", not bad and not (got and not any(got)), f"a read at the first middle byte returned no zero-filled data (HTTP {status}, {len(got)} bytes)")
        p = os.environ.get("TIERFS_EVENTS", "")
        if p:
            with open(p, "a") as f:
                f.write(json.dumps({"ts": time.time(), "id": id, "ev": "bad_chunk", "offset": head}) + "\n")
        time.sleep(90)
        kinds = event_kinds(id, t0)
        say("INFO", "D", f"events after the injected bad chunk: {sorted(set(kinds))}; alerts {alert_kinds_since(t0) or 'none'}")
        check("D", any(k.startswith(("switch", "restore")) or k == "bad_chunk" for k in kinds),
              "the automatic trigger reacted to the bad chunk (an event was logged)")
    finally:
        if row_of(id)["state"] == "failed":
            runner_cmd(["--mark-failed", id, "--undo"])


def sc_e():
    _scn_sub("E", "E")


def sc_f():
    _scn_sub("F", "F")


def sc_g():
    _scn_sub("G", "G")


def sc_h():
    _scn_sub("H", "H")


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
    hdr = {"X-Plex-Client-Identifier": "e2e-harness-transcode", "X-Plex-Session-Identifier": sid,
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
    if os.environ.get("TIERFS_EVENTS") and row["state"] == "offloaded":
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
    play must go on from where it stopped."""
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
        time.sleep(6)
        a = my_session(plex)
        check("Z", st == 200 and a is not None and a["state"] == "paused", f"paused through the proxy (HTTP {st}, session "
              f"{a['state'] if a else 'gone'})")
        if not a:
            return
        end = time.time() + pause_s
        while time.time() < end:
            time.sleep(min(60, max(1, end - time.time())))
        b = my_session(plex)
        check("Z", b is not None and b["rk"] == str(rk) and abs(b["vo"] - a["vo"]) < 5000,
              f"still paused on the same item after {pause_s} s (session {b['state'] if b else 'gone'})")
        ev = tail_events(ev0, id) or {}
        say("INFO", "Z", f"during the pause: row state {row_of(id)['state']}, slot timeouts {ev.get('slot_timeout', 0)}, "
            f"want events {ev.get('want', 0)}")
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

def _range_read(plex, key, start, length, out, client):
    """Read `length` bytes at `start` of a part through the server, the request a second direct-play
    client makes. Fills `out`: status, n, sha, zero (1 MiB blocks of only zeros), secs, error."""
    u = urllib.parse.urlparse(plex.base)
    t0, h, n, zero = time.time(), hashlib.sha256(), 0, 0
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=_wait_s())
    try:
        conn.request("GET", key, headers={"X-Plex-Token": plex.token, "X-Plex-Client-Identifier": client,
                                          "X-Plex-Session-Identifier": client, "Range": f"bytes={start}-{start + length - 1}"})
        r = conn.getresponse()
        out["status"] = r.status
        while r.status in (200, 206) and n < length:
            b = r.read(min(MIB, length - n))
            if not b:
                break
            zero += 0 if any(b) else 1
            h.update(b)
            n += len(b)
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
    end, now = time.time() + 30, ""
    while ok and time.time() < end and now != str(sid):
        time.sleep(3)
        _, au, su = _streams(plex, rk)
        now = _selected(au if kind == 2 else su)
    if ok:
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
        "D": sc_d, "E": sc_e, "F": sc_f, "G": sc_g, "H": sc_h,
        "T": sc_t, "S": sc_s, "Z": sc_z, "M": sc_m, "K": sc_k, "W": sc_w, "P": sc_p, "R": sc_r, "audit": sc_audit}


def main(argv):
    for name in argv or ["state"]:
        if name not in SCEN:
            print(f"unknown scenario {name}")
            return 2
        try:
            SCEN[name]()
        except SystemExit:
            raise
        except Exception as e:  # a harness bug must show as a FAIL, not a silent end
            say("FAIL", name, f"harness error: {type(e).__name__}: {str(e)[:120]}")
    p = sum(1 for k, _ in RESULTS if k == "PASS")
    f = sum(1 for k, _ in RESULTS if k == "FAIL")
    s = sum(1 for k, _ in RESULTS if k == "SKIP")
    print(f"SUMMARY pass={p} fail={f} skip={s}", flush=True)
    return 1 if f else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
