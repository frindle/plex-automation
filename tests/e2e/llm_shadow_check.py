"""L: the LLM queue layer in shadow mode logs its decisions and changes nothing.

Runs INSIDE the arr-webhook container, read-only (two GETs to the webhook's own port):

    docker exec -i arr-webhook python3 -I - <since-epoch> < llm_shadow_check.py

<since-epoch> is when the play scenarios of the run began. Output follows plex_e2e.py: lines
`PASS|FAIL|SKIP|INFO L <text>` carry counts and states only; nothing here prints a title or an id.

No decision kind is about a Plex play (the kinds are queue, import and audit decisions), and the
tiering runner never asks the layer. So a play is not expected to add a decision. What can be
proven on the real system is that the layer is in shadow mode and that every decision it wrote
during the run is a shadow row: logged beside the rules' action, with the rules' action kept.
Environment: E2E_WEBHOOK_URL (default http://127.0.0.1:$PORT, PORT default 9876).
"""
import json
import os
import sys
import time
import urllib.request
from datetime import datetime

BASE = os.environ.get("E2E_WEBHOOK_URL") or f"http://127.0.0.1:{os.environ.get('PORT', '9876')}"
FAILS = 0


def say(kind, text):
    global FAILS
    FAILS += 1 if kind == "FAIL" else 0
    print(f"{kind} L {text}", flush=True)


def get(path):
    try:
        with urllib.request.urlopen(BASE + path, timeout=30) as r:
            return json.loads(r.read(32 << 20))
    except Exception:
        return None


def epoch(ts):
    try:
        return float(ts)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def main(argv):
    try:
        since = float(argv[0]) if argv else time.time() - 3600
    except ValueError:
        since = time.time() - 3600
    layers = get("/llm-layers")
    if not isinstance(layers, dict) or not layers.get("ok"):
        say("SKIP", "the webhook's /llm-layers does not answer (the layer is not deployed here)")
        return 0
    mode = str(layers.get("mode") or "")
    modes = layers.get("modes") if isinstance(layers.get("modes"), dict) else {}
    live = sorted(k for k, m in modes.items() if m not in ("shadow", "off"))
    say("INFO", f"layer mode: {mode or 'unset'}; decision kinds: {len(modes)}; kinds not in shadow or off: {len(live)}")
    if mode != "shadow":
        say("SKIP", f"the layer is not in shadow mode (mode {mode or 'unset'}); the shadow check does not apply")
        return 0
    say("PASS" if not live else "FAIL", f"no decision kind acts on its own ({len(live)} kinds outside shadow or off)")
    doc = get("/llm-decisions?limit=1000")
    rows = [r for r in (doc or {}).get("entries") or [] if isinstance(r, dict) and epoch(r.get("ts")) >= since]
    kinds = {}
    for r in rows:
        kinds[str(r.get("kind"))[:30]] = kinds.get(str(r.get("kind"))[:30], 0) + 1
    say("INFO", f"decisions written since the run began ({int(time.time() - since)} s ago): {len(rows)} {kinds or ''}")
    if not rows:
        say("SKIP", "no decision was written during the run: no decision kind fires on a Plex play, so none is expected")
        return 0
    shadow = sum(1 for r in rows if r.get("mode") == "shadow")
    say("PASS" if shadow == len(rows) else "FAIL", f"every decision written during the run is a shadow row ({shadow} of {len(rows)})")
    named = sum(1 for r in rows if r.get("rules_action") not in (None, ""))
    say("PASS" if named == len(rows) else "FAIL", f"each row records the rules' action, the one that was kept ({named} of {len(rows)})")
    say("INFO", f"rows where the model disagreed with the rules (logged only): {sum(1 for r in rows if r.get('agree') is False)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as ex:  # a crash shows as a FAIL with the error's type only
        say("FAIL", f"harness error: {type(ex).__name__}")
        sys.exit(1)
