"""The test-only switch that makes a stretch of one row read as gone (runner._test_dead,
runner._ZeroRanges), used to watch a live stitch on a real file."""
import json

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


def test_env_names_the_file(tmp_path, monkeypatch):
    p = tmp_path / "dead.json"
    p.write_text(json.dumps({"c" * 16: [[0, 4]]}))
    monkeypatch.setenv("TIERING_TEST_DEAD_FILE", str(p))
    assert R._test_dead("c" * 16) == [(0, 4)]
