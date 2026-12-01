"""Unicast GDM registration: HELLO to the server's registration port, as the shim sends to the
multicast group. Used when multicast does not reach the server. Usage: hello.py <server-ip>"""
import socket
import sys
import time

DATA = (b"HELLO * HTTP/1.0\nName: e2e-headless\nRawName: e2e-headless\nPort: 3000\n"
        b"Content-Type: plex/media-player\nProduct: Plex MPV Shim\nProtocol: plex\nProtocol-Version: 1\n"
        b"Protocol-Capabilities: timeline,playback,navigation,playqueues\nVersion: 1.0\n"
        b"Resource-Identifier: e2e00000-0000-4000-8000-00000000e2e0\nDevice-Class: pc")
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
while True:
    for port in (32413, 32412):
        s.sendto(DATA, (sys.argv[1], port))
    time.sleep(30)
