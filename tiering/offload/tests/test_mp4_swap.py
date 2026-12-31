"""A swap whose old file is an .mp4 and whose new release is an .mkv: the queue takes the row and the
Plex item keeps its path stem (the extension changes); any other extension change stays refused."""
import os
import sys
from types import SimpleNamespace as NS

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from offload import substitute, swapqueue  # noqa: E402

D = NS(path_map=None)


def test_a_known_mp4_takes_an_mkv_release_but_no_other_new_extension():
    row = {"rating_key": "9", "lib_path": "/lib/Movie (2020).mp4"}
    assert substitute.name_change(row, "/r/Some.Release.mkv", D) is None
    assert "another extension" in substitute.name_change(row, "/r/Some.Release.avi", D)
    assert "another extension" in substitute.name_change({**row, "lib_path": "/lib/Movie (2020).avi"}, "/r/x.mkv", D)


def test_the_queue_takes_mp4_rows_but_not_other_containers(monkeypatch):
    from offload import runner
    monkeypatch.setattr(runner, "_test_hold", lambda i: False)
    t = swapqueue.Live.test_row
    assert t(None, {"id": "a", "lib_path": "/l/a.MP4"}) is False
    assert t(None, {"id": "a", "lib_path": "/l/a.avi"}) is True
