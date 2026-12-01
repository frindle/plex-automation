"""Headless Plex companion player: plex-mpv-shim with mpv's null video and audio outputs.

It is plex-mpv-shim's own main() with one addition: a control file. While `<state>/block`
exists the shim's HTTP control port is closed (the server gets "connection refused", the
way a player that refuses remote control behaves); when it is removed the port opens again.
Playback and the timeline the player sends to the server are not touched by the block.

No plex.tv account is used anywhere: the server tells the player where to fetch (address,
port, a short-lived delegation token) in each playMedia command.
"""
import os
import socket
import sys
import threading
import time

STATE = os.environ.get("E2E_STATE", os.path.expanduser("~/plexe2e"))


def main():
    from plex_mpv_shim import conffile
    from plex_mpv_shim.conf import settings
    from plex_mpv_shim.gdm import gdm
    conf_file = conffile.get("plex-mpv-shim", "conf.json")
    settings.load(conf_file)
    from plex_mpv_shim.cli_mgr import userInterface
    from plex_mpv_shim.player import playerManager
    from plex_mpv_shim.timeline import timelineManager
    from plex_mpv_shim.action_thread import actionThread
    from plex_mpv_shim.client import HttpServer

    gdm.clientDetails(settings.client_uuid, settings.player_name, settings.http_port,
                      "Plex MPV Shim", "1.0")
    gdm.start_all()
    port = int(settings.http_port)
    box = {"srv": HttpServer(port)}
    box["srv"].start()
    timelineManager.start()
    playerManager.timeline_trigger = timelineManager.trigger
    actionThread.start()
    playerManager.action_trigger = actionThread.trigger

    def watch():
        flag = os.path.join(STATE, "block")
        blocked = False
        while True:
            want = os.path.exists(flag)
            if want and not blocked:
                s = box["srv"].sock
                try:
                    s.shutdown(socket.SHUT_RDWR)  # wakes the accepting threads, stops listening
                except OSError:
                    pass
                s.close()
                blocked = True
                print("control port closed", flush=True)
            elif blocked and not want:
                box["srv"] = HttpServer(port)
                box["srv"].start()
                blocked = False
                print("control port open", flush=True)
            time.sleep(0.5)

    threading.Thread(target=watch, daemon=True).start()
    try:
        userInterface.run()
    except KeyboardInterrupt:
        pass
    finally:
        playerManager.terminate()
        gdm.stop_all()


if __name__ == "__main__":
    sys.exit(main())
