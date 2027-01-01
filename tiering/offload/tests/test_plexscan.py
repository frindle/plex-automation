"""plexscan.step: one forced request per whole file whose Plex checks are open; fakes for Plex and the clock."""
import os
import time
from types import SimpleNamespace as NS

from tiering.offload import plexscan, state as st

DAY = 86400


def world(tmp_path, status, **row):
    tmp_path.mkdir(exist_ok=True)
    db = st.open_db(str(tmp_path / "t.db"))
    now = time.time() + 1  # after the promoted event below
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
    w.skip = lambda r, rk: False
    w.step = lambda dt=0: plexscan.step(db, w.rows, w.done, w.now + dt, w.idle, lambda p: "77", ask, lambda rk: (w.episode, w.intro), lambda r, rk: w.skip(r, rk))
    return w


def test_open_checks_are_asked_once_for_a_promoted_file(tmp_path):
    w = world(tmp_path, (True, False))  # voices ran, credits did not (or gave up)
    assert w.step() and w.calls == [("77", ["credits"])]
    assert not w.step(DAY * 9) and len(w.calls) == 1  # never twice for the same name and size
    w2 = world(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path, (False, False), lib_path="/lib/a.mkv")
    w2.episode = True
    assert w2.step() and w2.calls == [("77", ["voiceActivity", "credits"])]  # intro is off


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


def test_intro_goes_with_the_constant(tmp_path, monkeypatch):
    monkeypatch.setattr(plexscan, "INTRO", True)
    w = world(tmp_path, (True, True))
    w.done.status = {("a.mkv", 5): (False, True)}
    w.episode = True
    assert w.step() and w.calls == [("77", ["voiceActivity", "intro"])]


def test_the_next_request_waits_by_the_size(tmp_path):
    w = world(tmp_path, (True, False), size=50_000_000_000)
    w.done.status = {("a.mkv", 50_000_000_000): (True, False)}  # 2 x 50 GB / 100 MB/s = 1000 s
    assert w.step() and st.kv_get(w.db, plexscan.WAIT) == w.now + 1000
    w.rows.append({**w.rows[0], "id": "b", "lib_path": "/lib/b.mkv", "imported_ts": w.now})
    w.done.status[("b.mkv", 50_000_000_000)] = (True, False)
    assert not w.step(900) and w.step(1001)


def test_a_file_offloaded_and_promoted_again_is_asked_again(tmp_path):
    w = world(tmp_path, (True, False))
    assert w.step() and not w.step(DAY)
    w.db.execute("UPDATE events SET ts=? WHERE kind='promoted'", (w.now + 2 * DAY,))
    assert w.step(3 * DAY) and len(w.calls) == 2


def test_skipped_items_and_gone_files(tmp_path):
    w = world(tmp_path, (True, False))
    w.skip = lambda r, rk: True  # a never section, or a second copy that is offloaded
    assert not w.step() and not w.calls
    st.kv_set(w.db, plexscan.KEY, {"gone.mkv:9": {"ok": 1}})
    w.skip = lambda r, rk: False
    assert w.step() and list(st.kv_get(w.db, plexscan.KEY)) == ["a.mkv:5"]


def test_a_clock_that_ran_ahead_does_not_block(tmp_path):
    w = world(tmp_path, (True, False))
    st.kv_set(w.db, plexscan.WAIT, w.now + 30 * DAY)
    assert w.step() and w.calls


def test_plex_that_lost_its_queue_is_asked_again_three_times_at_most(tmp_path):
    w = world(tmp_path, (True, False))
    w.done.errors, w.done.backup_ts = {("a.mkv", 5): (0, 1)}, 0
    assert w.step() and not w.step(DAY)  # no newer backup yet
    for n in (2, 3):
        w.done.backup_ts = w.now + n * 2 * DAY
        assert w.step(n * 2 * DAY + 1) and len(w.calls) == n
    w.done.backup_ts = w.now + 9 * DAY
    assert not w.step(9 * DAY + 1) and len(w.calls) == 3  # three in all
    w.done.errors = {("a.mkv", 5): (0, 2)}  # counts moved: Plex did work on it
    w2 = world(tmp_path / "c", (True, False))
    w2.done.errors = {("a.mkv", 5): (0, 1)}
    assert w2.step()
    w2.done.errors, w2.done.backup_ts = {("a.mkv", 5): (0, 2)}, w2.now + 2 * DAY
    assert not w2.step(2 * DAY + 1) and len(w2.calls) == 1
