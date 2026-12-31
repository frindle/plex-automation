"""offload-windows.tsv: the glacier mover must be able to tell our opens from plays."""
import os
import subprocess
import sys
import time

import pytest

from tiering.offload import windows


@pytest.fixture
def env(tmp_path):
    mnt = tmp_path / "mnt"
    media = mnt / "disk2" / "data" / "Media"
    for d in ("Movies/Film (2001)", "TV Shows/Show/Season 1", "TV Shows/Show/Season 2"):
        (media / d).mkdir(parents=True)
    (media / "Movies/Film (2001)/f.mkv").write_bytes(b"x")
    (media / "TV Shows/Show/Season 1/e1.mkv").write_bytes(b"x")
    out = tmp_path / "wake"
    out.mkdir()
    windows.install({"TIERING_OFFLOAD_WINDOWS": str(out / "offload-windows.tsv")})
    windows.configure(str(out / "offload-windows.tsv"), str(mnt))
    yield mnt / "disk2", out / "offload-windows.tsv"
    windows.configure("")


def lines(f):
    return [ln.split("\t") for ln in f.read_text().splitlines()] if f.exists() else []


def test_unit_names_follow_wake_logger():
    u = windows.unit_of
    assert u("data/Media/Movies/Film (2001)/f.mkv") == "data/Media/Movies/Film (2001)"
    assert u("data/Media/Movies/Film (2001)/Extras/x.mkv") == "data/Media/Movies/Film (2001)"
    assert u("data/Media/TV Shows/Show/Season 1/e1.mkv") == "data/Media/TV Shows/Show/Season 1"
    assert u("data/Media/TV Shows/Show/Season 1/Sub/e1.srt") == "data/Media/TV Shows/Show/Season 1"
    assert u("data/Media/TV Shows/Show/poster.jpg") == "data/Media/TV Shows/Show"


def test_open_writes_movie_and_season_line(env):
    disk, f = env
    with open(disk / "data/Media/Movies/Film (2001)/f.mkv", "rb"):
        pass
    with open(disk / "data/Media/TV Shows/Show/Season 1/e1.mkv", "rb"):
        pass
    got = lines(f)
    assert [g[2] for g in got] == ["data/Media/Movies/Film (2001)", "data/Media/TV Shows/Show/Season 1"]
    s, e = int(got[0][0]), int(got[0][1])
    assert abs(s - time.time()) < 5 and e == s + windows.LEASE


def test_line_written_when_the_work_fails(env):
    disk, f = env
    with pytest.raises(FileNotFoundError):
        open(disk / "data/Media/Movies/Film (2001)/missing.mkv", "rb")
    assert [g[2] for g in lines(f)] == ["data/Media/Movies/Film (2001)"]


def test_rename_delete_and_subprocess_count(env):
    disk, f = env
    s2 = disk / "data/Media/TV Shows/Show/Season 2"
    (s2 / "a.mkv").write_bytes(b"x")  # create
    os.rename(s2 / "a.mkv", s2 / "b.mkv")
    os.unlink(s2 / "b.mkv")
    assert [g[2] for g in lines(f)] == ["data/Media/TV Shows/Show/Season 2"]  # one line: still covered
    windows._until.clear()
    subprocess.run([sys.executable, "-c", "pass", str(disk / "data/Media/Movies/Film (2001)/f.mkv")])
    assert lines(f)[-1][2] == "data/Media/Movies/Film (2001)"


def test_other_places_do_not_count(env):
    disk, f = env
    (disk / ".stubs").mkdir()
    (disk / ".stubs/a.mkv").write_bytes(b"x")
    (disk / "data/other").mkdir()
    open(disk / "data/other/x", "w").close()
    assert lines(f) == []


def test_a_listing_writes_nothing(env):
    disk, f = env
    os.listdir(str(disk / "data/Media/Movies/Film (2001)"))
    list(os.scandir(str(disk / "data/Media/Movies/Film (2001)")))
    assert lines(f) == []


def test_reading_the_settings_turns_it_on(tmp_path):  # every job that runs our code beside the runner does that
    from tiering.offload import runner
    runner.Config.from_env({"TIERING_DB": str(tmp_path / "t.db"), "TIERING_OFFLOAD_WINDOWS": str(tmp_path / "w.tsv")})
    assert windows._cfg["path"] == str(tmp_path / "w.tsv")
    windows.configure("")


def test_covered_unit_is_not_written_again(env):
    disk, f = env
    p = disk / "data/Media/Movies/Film (2001)/f.mkv"
    for _ in range(5):
        open(p, "rb").close()
    assert len(lines(f)) == 1
    windows._until.clear()
    open(p, "rb").close()
    assert len(lines(f)) == 2


def test_old_lines_are_dropped_once_a_day(env):
    disk, f = env
    now = int(time.time())
    old, new = now - 31 * 86400, now - 86400
    f.write_text(f"{old - 300}\t{old}\tdata/Media/Movies/Old\n{new}\t{new + 300}\tdata/Media/Movies/Recent\n")
    windows._pruned_check = 0
    open(disk / "data/Media/Movies/Film (2001)/f.mkv", "rb").close()
    assert [g[2] for g in lines(f)] == ["data/Media/Movies/Recent", "data/Media/Movies/Film (2001)"]
    f.write_text(f"{old - 300}\t{old}\tdata/Media/Movies/Old\n")  # a second prune inside the day: no
    windows._pruned_check = 0
    windows._until.clear()
    open(disk / "data/Media/Movies/Film (2001)/f.mkv", "rb").close()
    assert lines(f)[0][2] == "data/Media/Movies/Old"


def test_no_path_no_file(tmp_path):
    assert windows.install({}) is False
    media = tmp_path / "mnt/disk1/data/Media/Movies/F"
    media.mkdir(parents=True)
    open(media / "f", "w").close()
    assert not list(tmp_path.rglob("*.tsv"))


def test_unwritable_folder_changes_nothing(env, tmp_path):
    disk, f = env
    windows.configure(str(tmp_path / "nowhere/offload-windows.tsv"), str(disk.parent))
    with open(disk / "data/Media/Movies/Film (2001)/f.mkv", "rb") as fh:
        assert fh.read() == b"x"
    assert not (tmp_path / "nowhere").exists()
    if os.geteuid() == 0:
        return  # root writes anywhere
    os.chmod(f.parent, 0o500)
    try:
        windows.configure(str(f), str(disk.parent))
        open(disk / "data/Media/Movies/Film (2001)/f.mkv", "rb").close()
        assert lines(f) == []
    finally:
        os.chmod(f.parent, 0o700)


def test_exchange_is_recorded(env):
    disk, f = env
    d = disk / "data/Media/Movies/Film (2001)"
    (d / "t").write_bytes(b"y")
    windows._until.clear()
    f.unlink()
    from tiering.offload import ops
    if not ops.exchange_available():
        pytest.skip("no renameat2 here")
    ops._exchange(str(d / "t"), str(d / "f.mkv"))
    assert lines(f)[-1][2] == "data/Media/Movies/Film (2001)"
