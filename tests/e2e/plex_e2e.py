"""End-to-end scenarios for the Plex Usenet offload, driven through a real Plex player.

Runs INSIDE the tiering container (it has the state DB, the events file and the server token in
its environment; the token is never printed and never leaves the container):

    docker exec -i tiering python3 -I - <scenario> [...] < plex_e2e.py

The player is a headless plex-mpv-shim in claude-sandbox (tests/e2e/player). The server learns of
it through GDM and then proxies remote-control commands to it, exactly as it does for a phone.

Output: lines `PASS|FAIL|SKIP|INFO <scenario> <text>` carry counts and states only. Lines that
start with `DETAIL ` hold ids and are sent to syslog by the job, never to the runner log.

Scenarios: up, AB (A + B), I, stop, C, D, E, F, G, H, state.
Environment: PLEX_URL, PLEX_TOKEN (container), TIERING_DB, TIERFS_EVENTS, TIERING_ALERTS (container);
E2E_SERVER_URL (the server address the PLAYER can reach), E2E_PLAYER_ID, E2E_SUBSTITUTE=1 (the
substitute PR is deployed; D to H skip without it).
"""
import hashlib
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PLAYER = os.environ.get("E2E_PLAYER_ID", "e2e00000-0000-4000-8000-00000000e2e0")
PROVIDER = "com.plexapp.plugins.library"
RESULTS = []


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


SCEN = {"diag": sc_diag, "up": sc_up, "state": sc_state, "AB": sc_ab, "I": sc_i, "stop": sc_stop, "C": sc_c,
        "D": sc_d, "E": sc_e, "F": sc_f, "G": sc_g, "H": sc_h}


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
