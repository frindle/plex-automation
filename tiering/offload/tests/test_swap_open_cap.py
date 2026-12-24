"""A swap waits while its file is open, but not for ever: an open nobody plays through is no viewer
(runner._open_idle). A Plex session and a player's read (a want) still hold it, however long the file was open."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import test_backups as TB  # noqa: E402
import test_substitute_runner as TR  # noqa: E402
from test_substitute_swap import OLD  # noqa: E402
from tiering.offload import runner as R  # noqa: E402


def _parked(tmp_path, monkeypatch):
    """a page-open swap held by an open file: no session, no want"""
    w, h, lost = TB._night(tmp_path, monkeypatch)
    h.deps.open_holders = lambda p: [4242]
    assert h.run._night_swaps(w.db, lost, {}, page=True) == []
    h.run.join()
    assert h.calls == [] and OLD in h.run.page_wait
    return w, h


def _retry(w, h, after):
    """the runner's passes over `after` seconds: the parked swap is looked at every PAGE_SWAP_RETRY"""
    for _ in range(round(after / R.PAGE_SWAP_RETRY)):
        w.t[0] += R.PAGE_SWAP_RETRY
        h.run._page_swap_retry(w.db)
        h.run.join()


def test_a_file_left_open_with_nobody_playing_holds_a_swap_only_for_the_cap(tmp_path, monkeypatch):
    w, h = _parked(tmp_path, monkeypatch)
    _retry(w, h, R.STUB_OPEN_CAP_S - R.PAGE_SWAP_RETRY)
    assert h.calls == [] and TR.owner_id(w) == OLD and OLD in h.run.page_wait
    _retry(w, h, R.PAGE_SWAP_RETRY_MAX)  # the first look after the cap
    assert TR.owner_id(w) != OLD and OLD not in h.run.page_wait


def test_a_players_read_starts_the_cap_over(tmp_path, monkeypatch):
    w, h = _parked(tmp_path, monkeypatch)
    _retry(w, h, R.STUB_OPEN_CAP_S - R.PAGE_SWAP_RETRY)
    monkeypatch.setattr(h.run, "_want_worker", lambda id: h.run.promote_running.discard(id))  # no promote here: the want counts
    h.run._want({"id": OLD, "ts": w.t[0]})  # tierfs: a Plex stream read the file (a session Plex lists comes the same way)
    h.run.join()
    h.run.watched.pop(OLD, None)  # as a promote that ended does: the want still counts
    _retry(w, h, R.STUB_OPEN_CAP_S - R.PAGE_SWAP_RETRY)  # long past the cap since the open, and no longer "watched"
    assert h.calls == [] and TR.owner_id(w) == OLD and OLD in h.run.page_wait
    _retry(w, h, R.WATCHED_TTL + 2 * R.PAGE_SWAP_RETRY_MAX)
    assert TR.owner_id(w) != OLD


def test_a_file_seen_closed_in_between_starts_the_cap_over(tmp_path, monkeypatch):
    w, h = _parked(tmp_path, monkeypatch)
    _retry(w, h, R.STUB_OPEN_CAP_S - R.PAGE_SWAP_RETRY)
    h.deps.open_holders = lambda p: []
    assert not h.run._someone_watching(w.st.get(w.db, OLD), w.t[0])  # any check that sees it closed
    h.deps.open_holders = lambda p: [4242]
    _retry(w, h, R.STUB_OPEN_CAP_S - R.PAGE_SWAP_RETRY)
    assert h.calls == [] and TR.owner_id(w) == OLD
    _retry(w, h, 2 * R.PAGE_SWAP_RETRY_MAX)
    assert TR.owner_id(w) != OLD


def test_an_open_nobody_looked_at_in_between_is_taken_as_a_new_one(tmp_path, monkeypatch):
    w, h, _lost = TB._night(tmp_path, monkeypatch)
    h.deps.open_holders = lambda p: [4242]
    assert h.run._replace_one(OLD, "remote permanently short") is False and h.calls == []
    assert h.run._replace_due(w.db, OLD)  # deferred: no try was used
    w.t[0] += R.STUB_OPEN_CAP_S + 1  # it may have been closed, and opened by another reader a second ago
    assert h.run._replace_one(OLD, "remote permanently short") is False and h.calls == []
    for _ in range(round(R.STUB_OPEN_CAP_S / R.PAGE_SWAP_RETRY)):  # seen open at every look since
        assert TR.owner_id(w) == OLD
        w.t[0] += R.PAGE_SWAP_RETRY
        done = h.run._replace_one(OLD, "remote permanently short")
    assert done is True and TR.owner_id(w) != OLD


def test_a_plex_session_holds_the_swap_however_long_the_file_has_been_open(tmp_path, monkeypatch):
    w, h = _parked(tmp_path, monkeypatch)
    h.fp.session = True  # paused or playing: Plex lists it
    _retry(w, h, R.STUB_OPEN_CAP_S + 2 * R.PAGE_SWAP_RETRY)
    assert h.calls == [] and TR.owner_id(w) == OLD and OLD in h.run.page_wait
