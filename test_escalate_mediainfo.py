"""mediainfo lane (root level, which is why ci.yml runs the root pytest): a parse failure of the
arr's mediainfo is code-fixable; the escalate module is stdlib only, so it loads by path."""
import importlib.util
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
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
