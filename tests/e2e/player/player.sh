#!/bin/bash
# Headless Plex player in claude-sandbox (run as the sandbox user).
#   player.sh install | start [server-ip] | stop | status | block | unblock
# State in ~/plexe2e: venv, cfg, pid file, log. Nothing here holds a token or a password.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
S=${E2E_STATE:-$HOME/plexe2e}
mkdir -p "$S/cfg/plex-mpv-shim"
case "${1:-}" in
install)
  command -v mpv >/dev/null && ldconfig -p 2>/dev/null | grep -q libmpv || sudo -n apt-get install -y --no-install-recommends mpv libmpv2 >/dev/null 2>&1
  [ -x "$S/v/bin/python" ] || python3 -m venv "$S/v" || exit 1
  "$S/v/bin/pip" install -q plex-mpv-shim python-mpv 2>&1 | tail -2
  cp "$HERE/conf.json" "$HERE/mpv.conf" "$S/cfg/plex-mpv-shim/"
  cp "$HERE/run_shim.py" "$HERE/hello.py" "$S/"
  echo "installed: $("$S/v/bin/pip" list 2>/dev/null | grep -ci 'plex-mpv-shim') shim, mpv $(mpv --version 2>/dev/null | head -1 | cut -d' ' -f2)" ;;
start)
  "$0" stop >/dev/null 2>&1
  rm -f "$S/block"
  ( cd "$S" && XDG_CONFIG_HOME="$S/cfg" E2E_STATE="$S" exec setsid nohup "$S/v/bin/python" "$S/run_shim.py" ) >"$S/shim.log" 2>&1 </dev/null 9>&- &
  echo $! >"$S/shim.pid"
  if [ -n "${2:-}" ]; then ( exec setsid nohup "$S/v/bin/python" "$S/hello.py" "$2" ) >/dev/null 2>&1 </dev/null 9>&- & echo $! >"$S/hello.pid"; fi
  sleep 3; "$0" status ;;
stop)
  for f in shim hello; do [ -f "$S/$f.pid" ] && kill "$(cat "$S/$f.pid")" 2>/dev/null; rm -f "$S/$f.pid"; done
  pkill -f "$S/run_shim.py" 2>/dev/null; pkill -f "$S/hello.py" 2>/dev/null; echo stopped ;;
status)
  if [ -f "$S/shim.pid" ] && kill -0 "$(cat "$S/shim.pid")" 2>/dev/null; then echo "shim: running"; else echo "shim: not running"; fi
  if (exec 3<>/dev/tcp/127.0.0.1/3000) 2>/dev/null; then echo "control port: open"; else echo "control port: closed"; fi ;;
block) touch "$S/block"; sleep 2; "$0" status ;;
unblock) rm -f "$S/block"; sleep 2; "$0" status ;;
*) echo "usage: player.sh install|start [server-ip]|stop|status|block|unblock"; exit 2 ;;
esac
