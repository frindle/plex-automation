"""The speed of what the service downloads from Usenet for files on their way back to disk, in one place.

`ask(nbytes, watched)` is the one function: call it before reading nbytes from the providers and it sleeps as long
as the speed limits need, then returns. `watched`: somebody plays the file (or a short start is fetched for a movie
page someone opened) -- those reads share WATCHED_MBIT; everything nobody watches shares AHEAD_MBIT and gives way:
while a watched read was asked for in the last GIVE_WAY_S it waits, so a viewer has the line. One line per process.
`give_way()` is that wait alone, for what the checks of other files read (PAR2, samples, imports).
The speeds are fixed (the owner's numbers), not settings; tests pass other numbers to Line."""
from __future__ import annotations

import threading
import time

GIVE_WAY_S = 2.0  # unwatched reads wait this long after the last watched one
WATCHED_MBIT = 500.0
AHEAD_MBIT = 100.0


class Line:
    """Two shared limits. A reservation scheme: each ask books its bytes after the ones booked before it, so
    the average speed holds however many threads ask, and nobody sleeps under the lock."""

    def __init__(self, watched_mbit=WATCHED_MBIT, ahead_mbit=AHEAD_MBIT, clock=time.monotonic, sleep=time.sleep):
        self.bps = {True: watched_mbit * 125_000.0, False: ahead_mbit * 125_000.0}  # bytes a second
        self.clock, self.sleep = clock, sleep
        self.free_at = {True: 0.0, False: 0.0}
        self.last_watched = -1e9
        self.mu = threading.Lock()

    def give_way(self, now_w=lambda: False) -> None:
        while not now_w():  # a viewer has the line: wait until none asked for GIVE_WAY_S, however long that is
            with self.mu:
                gap = self.last_watched + GIVE_WAY_S - self.clock()
            if gap <= 0:
                break
            self.sleep(min(gap, 1.0))  # short naps: a play that starts meanwhile is seen within a second

    def ask(self, nbytes: int, watched=False) -> None:
        """``watched``: a bool, or a callable asked again on every wait (the file may be played meanwhile)."""
        now_w = lambda: bool(watched() if callable(watched) else watched)  # noqa: E731
        self.give_way(now_w)
        watched = now_w()
        with self.mu:
            now = self.clock()
            if watched:
                self.last_watched = now
            start = now
            if self.bps[watched] > 0:
                start = max(start, self.free_at[watched])
                self.free_at[watched] = start + nbytes / self.bps[watched]
            wait = start - now
        if wait > 0:
            self.sleep(wait)


_line = Line()


def ask(nbytes: int, watched=False) -> None:
    """Sleep as long as the process's speed limits need before nbytes are read from the providers."""
    _line.ask(nbytes, watched)


def give_way() -> None:
    """Sleep while a viewer has the line. Before a read or an import of a check, which no limit counts."""
    _line.give_way()
