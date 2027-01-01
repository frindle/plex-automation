"""plexscan.step: one forced request per whole file whose Plex checks are open; fakes for Plex and the clock."""
import os
import time
from types import SimpleNamespace as NS

from tiering.offload import plexscan, state as st

DAY = 86400


def world(tmp_path, status, **row):
    tmp_path.mkdir(exist_ok=True)
    db = st.open_db(str(tmp_path / "t.db"))
    now = time.time()
    r = {"id": "a1", "lib_path": "/lib/a.mkv", "size": 5, "state": "whole", "imported_ts": now - 100 * DAY, **row}
    st.log_event(db, "a1", "promoted", {})
    calls = []
    w = NS(db=db, now=now, rows=[r], calls=calls, busy=False, fail=0, episode=False, intro=False,
           done=NS(status={("a.mkv", 5): status}))
    w.idle = lambda: not w.busy

    def ask(rk, kinds):
        if w.fail:
            w.fail -= 1
            raise OSError("down")
        calls.append((rk, kinds))
    w.ask = ask
    w.step = lambda dt=0: plexscan.step(db, w.rows, w.done, w.now + dt, w.idle, lambda p: "77", ask, lambda rk: (w.episode, w.intro))
    return w


def test_open_checks_are_asked_once_for_a_promoted_file(tmp_path):
    w = world(tmp_path, (True, False))  # voices ran, credits did not (or gave up)
    assert w.step() and w.calls == [("77", ["credits"])]
    assert not w.step(DAY * 9) and len(w.calls) == 1  # never twice for the same name and size
    w2 = world(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path, (False, False), lib_path="/lib/a.mkv")
    w2.episode = True
    assert w2.step() and w2.calls == [("77", ["voiceActivity", "credits", "intro"])]


def test_nothing_while_somebody_watches_nothing_for_finished_or_old_files(tmp_path):
    w = world(tmp_path, (True, False))
    w.busy = True
    assert not w.step() and not w.calls
    w.busy = False
    w.done.status = {("a.mkv", 5): (True, True)}
    assert not w.step()
    w.done.status = {("a.mkv", 5): (True, False)}
    w.db.execute("DELETE FROM events")
    assert not w.step()  # not promoted and imported 100 days ago: Plex had its chance


def test_a_failed_request_is_tried_a_day_later_three_times(tmp_path):
    w = world(tmp_path, (False, False))
    w.fail = 9
    assert w.step() and not w.step(60)  # failed; waits
    assert w.step(DAY + 1) and w.step(2 * DAY + 2) and not w.step(3 * DAY + 3) and not w.calls


def test_tierfs_gets_no_background_bytes_by_default():
    root = os.path.join(os.path.dirname(__file__), "..", "..", "..")
    assert 'TIERFS_BG_BYTES_PER_DAY: "${TIERFS_BG_BYTES_PER_DAY:-0}"' in open(os.path.join(root, "docker-compose.tiering.yml")).read()
    assert "\nTIERFS_BG_BYTES_PER_DAY=0\n" in open(os.path.join(root, ".env.example")).read()
