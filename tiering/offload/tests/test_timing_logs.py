"""Timing log lines: the qualify line's nzb sub-steps, the scan rate, the demote end."""
import logging
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_runner as T  # noqa: E402
from test_qualify import World  # noqa: E402

from tiering.offload import ops  # noqa: E402


def test_qualify_line_has_nzb_substeps(tmp_path, caplog):
    w = World(tmp_path)
    try:
        with caplog.at_level(logging.INFO, logger="tiering.offload.qualify"):
            assert w.run().ok
    finally:
        w.close()
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("qualify "))
    import re
    m = re.search(r"nzb \d+s \[(.*?)\]", line)
    assert m, line
    assert re.search(r"search \d+x \d+s", m.group(1)) and re.search(r"fetch 1x \d+s", m.group(1))
    assert re.search(r"stat \d+x \d+s", m.group(1))


def test_scan_logs_progress_and_final_line(tmp_path, monkeypatch, caplog):
    f = tmp_path / "f.bin"
    f.write_bytes(os.urandom(3 * ops.MIB))
    ticks = iter(range(0, 1000, 70))  # every clock read is 70 s later: each block logs progress
    monkeypatch.setattr(ops.time, "monotonic", lambda: next(ticks))
    with caplog.at_level(logging.INFO, logger="tiering.offload"):
        ops._scan(str(f), 3 * ops.MIB, ops.MIB, ops.MIB, label="abcd1234")
    msgs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("scan abcd1234")]
    assert any(" of " in m and "MB/s" in m for m in msgs[:-1])
    assert "GB in " in msgs[-1] and "MB/s" in msgs[-1]


def test_demote_end_line(tmp_path, monkeypatch, caplog):
    w = T.World(tmp_path, monkeypatch)
    w.row("a" * 20, 1, w.movie(1), "whole")
    with caplog.at_level(logging.INFO):
        w.run()
    assert any(r.getMessage().startswith(f"demote end {'a' * 16}: ok in ") for r in caplog.records)
