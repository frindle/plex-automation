"""The test-only switch that makes a stretch of one row read as gone (runner._test_dead,
runner._ZeroRanges), used to watch a live stitch on a real file."""
import json
from types import SimpleNamespace

import pytest

from tiering.offload import runner as R


class Inner:
    def __init__(self, data):
        self.data, self.calls = data, 0

    def read_range(self, remote, off, n):
        self.calls += 1
        return self.data[off:off + n]

    def size(self, remote):
        return len(self.data)


def test_no_file_or_no_entry_is_off(tmp_path):
    assert R._test_dead("a" * 16, str(tmp_path / "missing.json")) == []
    p = tmp_path / "dead.json"
    p.write_text(json.dumps({"b" * 16: [[0, 10]]}))
    assert R._test_dead("a" * 16, str(p)) == []
    p.write_text("not json")
    assert R._test_dead("b" * 16, str(p)) == []


def test_bad_spans_are_dropped(tmp_path):
    p = tmp_path / "dead.json"
    p.write_text(json.dumps({"a" * 16: [[10, 20], [5, 5], [-1, 3], [30, 40]]}))
    assert R._test_dead("a" * 16, str(p)) == [(10, 20), (30, 40)]


def test_zeros_only_inside_the_spans():
    data = bytes(range(1, 101))
    z = R._ZeroRanges(Inner(data), [(10, 20), (95, 200)])
    assert z.read_range("r", 0, 100) == data[:10] + bytes(10) + data[20:95] + bytes(5)
    assert z.read_range("r", 15, 10) == bytes(5) + data[20:25]
    assert z.read_range("r", 30, 10) == data[30:40]  # outside: untouched
    assert z.size("r") == 100  # everything else goes to the real reader


def test_a_span_is_gone_also_while_nothing_answers_and_every_other_byte_still_needs_its_answer():
    def cut_short(remote, off, n):
        raise OSError("IncompleteRead")
    inner = Inner(b"")
    inner.read_range = cut_short
    z = R._ZeroRanges(inner, [(10, 20)])
    assert z.read_range("r", 12, 8) == bytes(8)
    for off, n in ((30, 5), (15, 10), (5, 10)):  # outside, and partly outside
        with pytest.raises(OSError):
            z.read_range("r", off, n)


def test_articles_of_the_spans_read_as_gone_too():
    data = bytes(range(1, 101))
    inner = Inner(data)
    inner.read_articles = lambda remote, off, n: data[off:off + n]
    z = R._ZeroRanges(inner, [(10, 20)])
    assert z.read_articles("r", 5, 10) == data[5:10] + bytes(5)
    inner.read_articles = lambda remote, off, n: None
    assert z.read_articles("r", 5, 10) is None  # cannot tell stays cannot tell


def test_env_names_the_file(tmp_path, monkeypatch):
    p = tmp_path / "dead.json"
    p.write_text(json.dumps({"c" * 16: [[0, 4]]}))
    monkeypatch.setenv("TIERING_TEST_DEAD_FILE", str(p))
    assert R._test_dead("c" * 16) == [(0, 4)]


def test_a_test_donor_is_the_release_to_rebuild_from(tmp_path, monkeypatch):
    f = tmp_path / "donor.mkv"
    f.write_bytes(bytes(range(256)))
    p = tmp_path / "donor.json"
    p.write_text(json.dumps({"d" * 16: str(f), "e" * 16: str(tmp_path / "missing.mkv")}))
    monkeypatch.setenv("TIERING_TEST_DONOR_FILE", str(p))
    assert R._test_donor("e" * 16) is None and R._test_donor("x" * 16) is None
    live = R.LiveStitch(SimpleNamespace(db="unused", alerts=str(tmp_path / "a.jsonl"), alert_channel=None))
    live.id = "d" * 16
    reader, remote = live.pick()  # no search: the deps are never built
    assert remote == str(f) and reader.size(remote) == 256
    assert reader.read_range(remote, 250, 10) == bytes(range(250, 256))
    assert live.pick(remote=remote)[1] == remote  # a resume keeps it
    monkeypatch.setattr(live, "_deps", lambda: (_ for _ in ()).throw(LookupError("a real search")))
    with pytest.raises(LookupError, match="a real search"):
        live.pick(skip=[remote])  # it failed (a gap outside the test's stretch): a real release, as for any file
    assert live.used == []  # nothing to drop from AltMount after the promote


def test_a_test_unreadable_row_reads_nothing(tmp_path, monkeypatch):
    p = tmp_path / "unr.json"
    p.write_text(json.dumps({"f" * 16: True, "g" * 16: [[0, 4]]}))
    monkeypatch.setenv("TIERING_TEST_UNREADABLE_FILE", str(p))
    assert R._test_unreadable("f" * 16)
    assert not R._test_unreadable("g" * 16) and not R._test_unreadable("x" * 16)  # only a plain true
    assert not R._test_unreadable("f" * 16, str(tmp_path / "missing.json"))
    with pytest.raises(R.TestUnreadable) as e:
        R._Unreadable().read_range("r", 0, 10)
    assert e.value.errno == 5 and e.value.span_s == 0
    with pytest.raises(OSError):
        R._Unreadable().read_articles("r", 0, 10)


def test_a_route_row_is_unreadable_and_route(tmp_path, monkeypatch):
    p = tmp_path / "unr.json"
    p.write_text(json.dumps({"a" * 16: True, "b" * 16: "route", "c" * 16: "yes"}))
    monkeypatch.setenv("TIERING_TEST_UNREADABLE_FILE", str(p))
    assert R._test_unreadable("a" * 16) and not R._test_route("a" * 16)
    assert R._test_unreadable("b" * 16) and R._test_route("b" * 16) and R._test_row("b" * 16)
    assert not R._test_unreadable("c" * 16) and not R._test_route("c" * 16)
    monkeypatch.setenv("TIERING_TEST_UNREADABLE_FILE", str(tmp_path / "missing.json"))
    assert not R._test_unreadable("b" * 16) and not R._test_route("b" * 16)


def _route_rig(tmp_path, monkeypatch, mark, **kw):
    from offload import ops
    from test_substitute import world
    from test_substitute_runner import OLD, runner_for
    f = tmp_path / "unreadable.json"
    f.write_text(json.dumps({OLD: mark}))
    monkeypatch.setenv("TIERING_TEST_UNREADABLE_FILE", str(f))
    w = world(tmp_path, monkeypatch, **kw)
    h = runner_for(tmp_path, monkeypatch, w)
    h.run._auto_switch = lambda *a, **k: "no_session"
    h.run._after(w.db, OLD, "promote", ops.Result(False, "failed", 0, "remote unreadable"))
    h.run.join()
    return h, OLD


def test_a_route_row_unreadable_promote_takes_a_release_replace(tmp_path, monkeypatch):
    h, old = _route_rig(tmp_path, monkeypatch, "route")
    assert h.calls == [old] and h.lost == []


def test_a_plain_true_row_unreadable_promote_never_substitutes_or_goes_lost(tmp_path, monkeypatch):
    h, _ = _route_rig(tmp_path, monkeypatch, True)
    assert h.calls == [] and h.lost == []


def test_a_route_row_with_no_replacement_never_goes_lost(tmp_path, monkeypatch):
    h, old = _route_rig(tmp_path, monkeypatch, "route", planned=None, found=None)
    assert h.calls == [old] and h.lost == []


def test_a_route_mark_dropped_mid_promote_is_still_the_tests_failure(tmp_path, monkeypatch):
    # live 12-22: the test ended (and dropped its mark) 4 min before the promote it started failed
    from offload import ops
    from test_substitute import world
    from test_substitute_runner import OLD, runner_for
    f = tmp_path / "unreadable.json"
    f.write_text(json.dumps({OLD: "route"}))
    monkeypatch.setenv("TIERING_TEST_UNREADABLE_FILE", str(f))
    w = world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    h.run._auto_switch = lambda *a, **k: "no_session"
    night = {}
    h.run._tonight = lambda now: night
    h.run._save_night = lambda: None

    def promote(db, row, apply, **kw):
        f.write_text("{}")  # the test's trap runs while the promote reads
        return ops.Result(False, "failed", 0, "remote unreadable")
    h.deps.promote = promote
    h.run._promote_one(w.db, OLD, w.st.get(w.db, OLD))
    h.run.join()
    assert "failed" not in night  # the night's demotes go on
    assert h.calls == [OLD] and h.lost == []  # still the route: the real replace, never the lost flow
    assert h.run.test_marked == {}


@pytest.mark.parametrize("due", [True, False])
def test_a_route_mark_dropped_mid_promote_with_no_replacement_never_goes_lost(tmp_path, monkeypatch, due):
    from offload import ops
    from test_substitute import world
    from test_substitute_runner import OLD, runner_for
    f = tmp_path / "unreadable.json"
    f.write_text(json.dumps({OLD: "route"}))
    monkeypatch.setenv("TIERING_TEST_UNREADABLE_FILE", str(f))
    w = world(tmp_path, monkeypatch, planned=None, found=None)
    h = runner_for(tmp_path, monkeypatch, w)
    h.run._auto_switch = lambda *a, **k: "no_session"
    h.run._replace_due = lambda db, id: due
    h.run._tonight = lambda now: {}
    h.run._save_night = lambda: None

    def promote(db, row, apply, **kw):
        f.write_text("{}")
        return ops.Result(False, "failed", 0, "remote unreadable")
    h.deps.promote = promote
    h.run._promote_one(w.db, OLD, w.st.get(w.db, OLD))
    h.run.join()
    assert h.calls == ([OLD] if due else []) and h.lost == []


def test_a_running_promote_whose_test_ended_mid_promote_does_not_block_demotes(tmp_path, monkeypatch):
    from offload import runner as R
    from test_substitute import world
    from test_substitute_runner import OLD, runner_for
    h = runner_for(tmp_path, monkeypatch, world(tmp_path, monkeypatch))
    monkeypatch.setattr(R, "_test_row", lambda i: False)  # the test's mark is gone
    monkeypatch.setattr(R, "night_start", lambda *a: 0.0)
    h.run.complete = h.run.history_ok = True
    h.run._tonight = lambda now: {"failed": 0, "bytes": 0, "indexers_hold": 0.0}
    h.run.promote_running = {OLD}
    h.run.test_marked[OLD] = {"row": True}
    assert h.run._demote_block(1000.0) != "a promote is pending"
    h.run.test_marked.clear()
    assert h.run._demote_block(1000.0) == "a promote is pending"


def test_after_its_test_a_row_is_read_from_the_kept_copy(tmp_path, monkeypatch):
    id, data = "d" * 16, bytes(range(100))
    copy, holds, dead = tmp_path / "x.orig", tmp_path / "holds.json", tmp_path / "dead.json"
    copy.write_bytes(data)
    holds.write_text(json.dumps({id: {"hold_path": str(copy)}}))
    dead.write_text(json.dumps({id: [[0, 4]]}))
    monkeypatch.setenv("TIERING_TEST_HOLDCOPY_FILE", str(holds))
    monkeypatch.setenv("TIERING_TEST_DEAD_FILE", str(dead))
    monkeypatch.setenv("TIERING_TEST_HOLD_FILE", str(tmp_path / "none.json"))
    usenet, waits = Inner(data), []
    rd = R._HeldCopy(usenet, {"id": id, "size": 100}, sleep=waits.append)
    assert rd.read_range("r", 10, 20) == data[10:30] and usenet.calls == 1  # the test runs: Usenet
    dead.write_text("{}")
    assert rd.read_range("r", 10, 20) == data[10:30] and usenet.calls == 1  # it is over: the copy, paced
    assert waits == [20 / rd.BPS]
    assert rd.read_range("r", 10, 20) == data[10:30] and usenet.calls == 2  # asked again (its hash was wrong): Usenet
    rd.urgent = lambda: True
    assert rd.read_range("r", 30, 20) == data[30:50] and usenet.calls == 2 and len(waits) == 1  # a viewer waits: no pace
    with monkeypatch.context() as m:
        m.setattr(R._LocalReader, "read_range", lambda self, p, off, n: data[off:off + n - 1])
        assert rd.read_range("r", 50, 20) == data[50:70] and usenet.calls == 3  # a short read is not an answer
    copy.write_bytes(data[:50])
    assert rd.read_range("r", 0, 10) == data[:10] and usenet.calls == 4  # a cut copy is never used
    copy.unlink()
    assert rd.read_range("r", 0, 10) == data[:10] and usenet.calls == 5
    assert rd.size("r") == 100  # everything else goes to the real reader
