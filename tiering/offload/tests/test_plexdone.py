import os
import sqlite3
import time

from tiering.offload import plexdone

VOICES, CREDITS = '"pv:voiceActivityDetectionVersion":"1"', '"pv:credits":"v=4"'  # as Plex writes them, in JSON


def _backup(folder, rows, day="2026-01-02", age=0.0):
    p = folder / f"com.plexapp.plugins.library.db-{day}"
    p.unlink(missing_ok=True)
    db = sqlite3.connect(p)
    db.execute("CREATE TABLE media_parts (file TEXT, size INTEGER, extra_data TEXT, deleted_at INTEGER)")
    db.executemany("INSERT INTO media_parts VALUES (?, ?, ?, NULL)", rows)
    db.commit()
    db.close()
    os.utime(p, (time.time() - age,) * 2)
    return p


def _row(name, size=5, state="whole", came=None, seen=0.0):
    return {"id": name, "lib_path": f"/lib/{name}.mkv", "size": size, "state": state, "imported_ts": came, "created_ts": seen}


def test_a_file_waits_for_both_checks_then_goes_after_two_weeks(tmp_path):
    folder = tmp_path / "Plex DBs"
    folder.mkdir()
    _backup(folder, [("/plex/done.mkv", 5, VOICES + "," + CREDITS),
                     ("/plex/tried.mkv", 5, '"pv:vadErrorCount":"1","pv:creditsDetectionErrorCount":"2"'),
                     ("/plex/gaveup.mkv", 5, '"pv:vadErrorCount":"4","pv:creditsDetectionErrorCount":"5"'),
                     ("/plex/half.mkv", 5, VOICES), ("/plex/newcopy.mkv", 4, VOICES + "," + CREDITS)])
    (folder / "com.plexapp.plugins.library.db").write_text("the live database is never opened")
    gate = plexdone.PlexDone(str(folder))
    now = time.time()
    rows = [_row(n, seen=now) for n in ("done", "tried", "gaveup", "half", "newcopy")] + [_row("unknown", came=now), _row("resumed", state="offloading")]
    old = _row("old", came=now - plexdone.WAIT, seen=now)  # the arr's date counts, not the day the service met it
    assert gate.ready([old], now) == [old]

    def ids(at):
        return [r["id"] for r in gate.ready(rows, at)]

    assert ids(now) == ["done", "gaveup", "resumed"]  # one or two errors: Plex still tries
    _backup(folder, [("/plex/half.mkv", 5, VOICES + "," + CREDITS)], day="2026-01-05")  # the newest one counts
    assert ids(now + 60) == ["half", "resumed"]
    os.utime(folder / "com.plexapp.plugins.library.db-2026-01-05", (now + plexdone.WAIT,) * 2)
    assert ids(now + plexdone.WAIT + 60) == [r["id"] for r in rows]


def test_a_backup_being_written_keeps_what_the_last_one_said(tmp_path):
    _backup(tmp_path, [("/plex/done.mkv", 5, VOICES + "," + CREDITS)])
    gate, now = plexdone.PlexDone(str(tmp_path)), time.time()
    rows = [_row("done", seen=now), _row("new", seen=now)]
    assert gate.ready(rows, now) == rows[:1]
    (tmp_path / "com.plexapp.plugins.library.db-2026-01-05").write_text("half written" * 99)
    assert gate.ready(rows, now) == rows[:1]
    _backup(tmp_path, [("/plex/new.mkv", 5, b"\x00")], day="2026-01-05")  # marks that are no text
    assert gate.ready(rows, now) == rows[:1]


def test_without_a_usable_backup_nothing_is_held(tmp_path):
    rows = [_row("a", seen=time.time())]
    gate = plexdone.PlexDone(str(tmp_path))
    assert gate.ready(rows, time.time()) == rows  # none
    p = _backup(tmp_path, [], age=plexdone.STALE + 60)
    assert gate.ready(rows, time.time()) == rows  # too old
    p.write_text("not a database, and long enough to be read as a broken one" * 20)
    assert gate.ready(rows, time.time()) == rows  # broken


def test_a_file_goes_once_plex_has_checked_files_that_came_later(tmp_path):
    _backup(tmp_path, [("/plex/late.mkv", 5, VOICES + "," + CREDITS)])
    gate, now = plexdone.PlexDone(str(tmp_path)), time.time()
    skipped, recent = _row("skipped", came=now - 10 * 86400), _row("recent", came=now - 2 * 86400)
    late = _row("late", came=now - 1 * 86400)
    assert gate.ready([skipped, recent, late], now) == [skipped, late]  # Plex passed the first; the second is within the margin


def test_a_file_with_errors_is_not_passed_over(tmp_path):
    _backup(tmp_path, [("/plex/late.mkv", 5, VOICES + "," + CREDITS), ("/plex/e.mkv", 5, '"pv:vadErrorCount":"2"')])
    gate, now = plexdone.PlexDone(str(tmp_path)), time.time()
    e, clean, late = _row("e", came=now - 10 * 86400), _row("clean", came=now - 10 * 86400), _row("late", came=now - 86400)
    assert gate.ready([e, clean, late], now) == [clean, late]  # Plex still retries e: the 60 days apply


def test_status_says_whether_a_check_ran_not_whether_it_gave_up(tmp_path):
    _backup(tmp_path, [("/plex/x.mkv", 5, VOICES + ',"pv:creditsDetectionErrorCount":"4"')])
    gate = plexdone.PlexDone(str(tmp_path))
    assert gate.ready([], time.time()) == [] and gate.status == {("x.mkv", 5): (True, False)}
    assert ("x.mkv", 5) in gate.done  # 4 errors: given up, so it may be offloaded, but the request still asks
