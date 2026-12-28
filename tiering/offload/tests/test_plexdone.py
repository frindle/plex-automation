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


def _row(folder, name, size=5, state="whole"):
    p = folder / f"{name}.mkv"
    p.write_bytes(b"x")
    return {"id": name, "lib_path": str(p), "size": size, "state": state}


def test_a_file_waits_for_both_checks_then_goes_after_two_weeks(tmp_path):
    folder = tmp_path / "Plex DBs"
    folder.mkdir()
    _backup(folder, [("/plex/done.mkv", 5, VOICES + "," + CREDITS),
                     ("/plex/tried.mkv", 5, '"pv:vadErrorCount":"1","pv:creditsDetectionErrorCount":"2"'),
                     ("/plex/half.mkv", 5, VOICES), ("/plex/newcopy.mkv", 4, VOICES + "," + CREDITS)])
    (folder / "com.plexapp.plugins.library.db").write_text("the live database is never opened")
    gate = plexdone.PlexDone(str(folder))
    rows = [_row(tmp_path, n) for n in ("done", "tried", "half", "newcopy", "unknown")] + [_row(tmp_path, "resumed", state="offloading")]
    os.utime(tmp_path / "half.mkv", (1, 1))  # the release's own old date: the file still came just now
    now = time.time()

    def ids(at):
        return [r["id"] for r in gate.ready(rows, at)]

    assert ids(now) == ["done", "tried", "resumed"]
    _backup(folder, [("/plex/half.mkv", 5, VOICES + "," + CREDITS)], day="2026-01-05")  # the newest one counts
    assert ids(now + 60) == ["half", "resumed"]
    os.utime(folder / "com.plexapp.plugins.library.db-2026-01-05", (now + plexdone.WAIT,) * 2)
    assert ids(now + plexdone.WAIT + 60) == [r["id"] for r in rows]


def test_without_a_usable_backup_nothing_is_held(tmp_path):
    rows = [_row(tmp_path, "a")]
    gate = plexdone.PlexDone(str(tmp_path))
    assert gate.ready(rows, time.time()) == rows  # none
    p = _backup(tmp_path, [], age=plexdone.STALE + 60)
    assert gate.ready(rows, time.time()) == rows  # too old
    p.write_text("not a database, and long enough to be read as a broken one" * 20)
    assert gate.ready(rows, time.time()) == rows  # broken
