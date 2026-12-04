"""mediainfo lane (root level, which is why ci.yml runs the root pytest): a parse failure of the
arr's mediainfo is code-fixable; the escalate module is stdlib only, so it loads by path."""
import importlib.util
import json
import os

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_spec = importlib.util.spec_from_file_location("escalate_under_test", os.path.join(HERE, "tiering", "offload", "escalate.py"))
escalate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(escalate)


def test_mediainfo_is_a_local_lane_that_points_at_arr_health():
    lane = escalate.LANES["mediainfo"]
    assert lane["lane"] == "local" and lane["default_file"] == "arr_health.py"
    assert os.path.exists(os.path.join(HERE, lane["default_file"]))
    assert os.path.exists(os.path.join(HERE, lane["fixture"]))
    assert escalate.min_count("mediainfo") == 3


def test_a_repeated_parse_failure_is_reported_once_it_reaches_three():
    sent = []

    class Res:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    rep = escalate.Reporter("o/r", "mediainfo", "http://q.example.test", "t" * 32, mode="on",
                            opener=lambda req, timeout=None: (sent.append(json.loads(req.data)), Res())[1])
    got = [rep.note("parse", "mediainfo-unparsed", b'{"message": "bad /mnt/x/Title (2020).mkv"}') for _ in range(3)]
    assert got == [False, False, True]
    b = sent[0]
    assert b["error_class"] == "code-fixable" and b["pointer"]["fn"] == "mediainfo_error_paths"
    assert "Title" not in json.dumps(b) and "/mnt" not in json.dumps(b)


def test_one_unmatched_record_over_many_passes_counts_once_and_is_not_filed():
    """arr_health re-reads the newest log page every pass; the same drift line must count once."""
    import sys
    sys.path.insert(0, HERE)
    from tiering.offload import escalate as real
    import arr_health as ah
    from test_arr_health import FakeIO
    sent = []

    class Res:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    rep = real.Reporter("o/r", "mediainfo", "http://q.example.test", "t" * 32, mode="on",
                        opener=lambda req, timeout=None: (sent.append(json.loads(req.data)), Res())[1])
    real._shared["mediainfo"] = rep
    try:
        io = FakeIO()
        io.logs["Sonarr"] = [{"time": "2026-11-15T10:00:00Z", "level": "error",
                              "message": "Unable to parse media info from file: /data/Media/TV/Show A/Show A - S01E02.flv: x"}]
        st = {}
        for i in range(10):
            ah.broken_files_pass(io, st, 1000 + i)
        assert sent == []
        key = next(k for k in rep._rows)
        assert rep._rows[key]["count"] == 1
        assert "Show A" not in json.dumps(rep._rows) and "/data" not in json.dumps(rep._rows)
        # a new record is a new event
        io.logs["Sonarr"].insert(0, {"time": "2026-11-16T10:00:00Z", "level": "error", "message": io.logs["Sonarr"][0]["message"]})
        ah.broken_files_pass(io, st, 2000)
        assert rep._rows[key]["count"] == 2
    finally:
        real._shared.pop("mediainfo", None)
