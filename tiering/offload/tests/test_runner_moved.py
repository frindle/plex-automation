"""`_l_gone`, `_l_moved` and the want fast path: a play of a file the arr renamed or moved.
Fakes only (World and FakeState from test_runner), synthetic paths."""
import dataclasses
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_runner as T  # noqa: E402
from offload import runner as R  # noqa: E402

World, NIGHT, DAY = T.World, T.NIGHT, 86400.0


class FakeArrs:
    def __init__(self, loc=None, boom=False):
        self.loc, self.boom, self.asked = loc, boom, []

    def locate(self, row):
        self.asked.append(row["id"])
        if self.boom:
            raise RuntimeError("arr down")
        return self.loc


def loc(*paths, has_file=True, queued=False):
    return {"paths": list(paths), "has_file": has_file, "queued": queued}


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    st = world.state
    st.followed = []
    st.by_path = lambda db, p: next((dict(r) for r in st.rows.values() if r["lib_path"] == p), None)
    st.note_only_follow = lambda db, old, new: st.followed.append((old, new))
    world.arrs = FakeArrs()
    world.runner.deps = dataclasses.replace(world.runner.deps, arrs=lambda: world.arrs)
    world.runner._gone_due, world.runner._gone_overdue = [], 0
    return world


def offloaded(w, id="a1", name="old.mkv"):
    p = str(w.tmp / "lib" / name)
    w.row(id, 1, p, "offloaded")
    return p


def rename(w, old, new_name):
    """The arr renamed the link: the symlink to /tfs/<id> is now at another path."""
    new = str(w.tmp / "lib" / new_name)
    os.rename(old, new)
    return new


def db(w):
    return w.runner._open()


# ---------------------------------------------------------------- _l_moved


def test_l_moved_follows_the_link_the_arr_renamed(w):
    old = offloaded(w)
    new = rename(w, old, "new.mkv")
    row = w.state.get(None, "a1")
    assert w.runner._l_moved(db(w), row, loc(new)) is True
    assert w.state.rows["a1"]["lib_path"] == new
    assert [e[1] for e in w.state.evlog] == ["l_moved"]
    assert w.state.followed == [(old, new)]


def test_l_moved_ignores_a_path_that_is_not_this_ids_link(w):
    old = offloaded(w)
    other = str(w.tmp / "lib" / "other.mkv")
    os.symlink("/tfs/zzz.mkv", other)  # a link of another id
    os.unlink(old)
    assert w.runner._l_moved(db(w), w.state.get(None, "a1"), loc(other)) is False
    assert w.state.rows["a1"]["lib_path"] == old


def test_l_moved_ignores_a_regular_file_and_a_missing_path(w):
    old = offloaded(w)
    os.unlink(old)
    reg = str(w.tmp / "lib" / "reg.mkv")
    open(reg, "w").close()
    gone = str(w.tmp / "lib" / "nope.mkv")
    assert w.runner._l_moved(db(w), w.state.get(None, "a1"), loc(reg, gone)) is False
    assert w.state.rows["a1"]["lib_path"] == old


def test_l_moved_refuses_a_path_another_row_holds(w):
    old = offloaded(w)
    new = rename(w, old, "new.mkv")
    w.row("b2", 2, new, "offloaded", symlink=False)
    assert w.runner._l_moved(db(w), w.state.get(None, "a1"), loc(new)) is False
    assert w.state.rows["a1"]["lib_path"] == old and w.state.evlog == []


def test_l_moved_dry_run_changes_nothing(w):
    old = offloaded(w)
    new = rename(w, old, "new.mkv")
    w.runner.cfg = dataclasses.replace(w.runner.cfg, apply=False)
    assert w.runner._l_moved(db(w), w.state.get(None, "a1"), loc(new)) is True
    assert w.state.rows["a1"]["lib_path"] == old and w.state.evlog == []


def test_l_moved_skips_the_recorded_path_itself(w):
    old = offloaded(w)
    assert w.runner._l_moved(db(w), w.state.get(None, "a1"), loc(old)) is False


# ---------------------------------------------------------------- _l_gone


def test_l_gone_follows_a_rename_and_clears_the_mark(w):
    old = offloaded(w)
    new = rename(w, old, "new.mkv")
    w.arrs.loc = loc(new)
    used = w.runner._l_gone(db(w), w.state.get(None, "a1"), NIGHT, [10])
    assert used is True
    assert w.state.rows["a1"]["lib_path"] == new
    assert "a1" not in w.runner._gone_load(db(w))


def test_l_gone_without_arr_clients_asks_nothing(w):
    old = offloaded(w)
    os.unlink(old)
    w.runner.deps = dataclasses.replace(w.runner.deps, arrs=None)
    assert w.runner._l_gone(db(w), w.state.get(None, "a1"), NIGHT, [10]) is False
    assert w.arrs.asked == []


def test_l_gone_asks_at_most_once_an_hour_and_respects_the_budget(w):
    old = offloaded(w)
    os.unlink(old)
    row = w.state.get(None, "a1")
    w.arrs.loc = loc(has_file=True)
    assert w.runner._l_gone(db(w), row, NIGHT, [0]) is False  # budget spent: no lookup
    assert w.arrs.asked == []
    assert w.runner._l_gone(db(w), row, NIGHT, [10]) is True
    assert w.runner._l_gone(db(w), row, NIGHT + 60, [10]) is False  # inside the hour
    assert w.runner._l_gone(db(w), row, NIGHT + R.GONE_LOOKUP_EVERY + 1, [10]) is True
    assert w.arrs.asked == ["a1", "a1"]


def test_l_gone_marks_due_only_after_the_grace_and_only_when_the_arr_has_no_file(w):
    old = offloaded(w)
    os.unlink(old)
    row = w.state.get(None, "a1")
    w.arrs.loc = loc(has_file=False)
    w.runner._l_gone(db(w), row, NIGHT, [10])
    assert w.runner._gone_due == []  # grace not reached
    later = NIGHT + R.GONE_DAYS * DAY + 10
    w.runner._l_gone(db(w), row, later, [10])
    assert [r["id"] for r, _, _ in w.runner._gone_due] == ["a1"]
    # the arr says it has a file: never due
    w.runner._gone_due.clear()
    w.arrs.loc = loc(has_file=True)
    w.runner._l_gone(db(w), row, later + R.GONE_LOOKUP_EVERY + 1, [10])
    assert w.runner._gone_due == []


def test_l_gone_an_arr_that_does_not_answer_marks_nothing(w):
    old = offloaded(w)
    os.unlink(old)
    w.arrs.boom = True
    later = NIGHT + R.GONE_DAYS * DAY + 10
    w.runner._gone_cache = {"a1": NIGHT}
    w.runner._l_gone(db(w), w.state.get(None, "a1"), later, [10])
    assert w.runner._gone_due == [] and w.state.rows["a1"]["state"] == "offloaded"


# ---------------------------------------------------------------- the want fast path


def test_want_on_a_renamed_row_follows_the_arr_before_the_promote(w):
    old = offloaded(w)
    new = rename(w, old, "new.mkv")
    w.arrs.loc = loc(new)
    w.runner.promote_running.add("a1")
    w.runner._want_worker("a1")
    assert w.state.rows["a1"]["lib_path"] == new
    assert w.arrs.asked == ["a1"]
    assert w.ops("promote") == ["a1"]


def test_want_relocate_is_spaced_per_row(w):
    old = offloaded(w)
    os.unlink(old)
    w.arrs.loc = loc(has_file=True)
    r = w.runner
    assert r._want_relocate(db(w), "a1") is False
    assert r._want_relocate(db(w), "a1") is False  # inside WANT_LOCATE_SPACING
    assert w.arrs.asked == ["a1"]
    w.clock.t += R.WANT_LOCATE_SPACING + 1
    r._want_relocate(db(w), "a1")
    assert w.arrs.asked == ["a1", "a1"]


def test_want_relocate_hourly_cap_bounds_arr_load(w):
    r = w.runner
    ids = [f"r{i}" for i in range(R.WANT_LOCATE_PER_HOUR + 5)]
    for i, id in enumerate(ids):
        p = str(w.tmp / "lib" / f"{id}.mkv")
        w.row(id, i, p, "offloaded")
        os.unlink(p)
    w.arrs.loc = loc(has_file=True)
    for id in ids:
        r._want_relocate(db(w), id)
    assert len(w.arrs.asked) == R.WANT_LOCATE_PER_HOUR
    w.clock.t += 3601
    r._want_relocate(db(w), ids[-1])
    assert len(w.arrs.asked) == R.WANT_LOCATE_PER_HOUR + 1


def test_want_relocate_asks_nothing_when_l_is_there_or_row_not_offloaded(w):
    offloaded(w)
    r = w.runner
    assert r._want_relocate(db(w), "a1") is False  # L present
    p = str(w.tmp / "lib" / "x.mkv")
    w.row("w1", 5, p, "whole")
    os.unlink(p)
    assert r._want_relocate(db(w), "w1") is False
    assert r._want_relocate(db(w), "nope") is False
    assert w.arrs.asked == []


def test_want_relocate_survives_an_arr_that_fails(w):
    old = offloaded(w)
    os.unlink(old)
    w.arrs.boom = True
    assert w.runner._want_relocate(db(w), "a1") is False
    assert w.state.rows["a1"]["lib_path"] == old
