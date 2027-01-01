"""A Matroska file whose video cues stop a minute or more before its end (even after the walk): what lies behind the last cue
stays on disk (the punch ends at that cue), so the file is offloaded when those bytes are few; over the cap it stays refused."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from test_hdrkeep import _probe_unknown, _setup, needs_punch  # noqa: E402
from test_subkeep import make_mkv as make_big  # noqa: E402
from tiering.offload import ops  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from tiering.offload import stitch as sx  # noqa: E402

FEW = [2_000_000] * 39 + [1_150_000] * 31  # cues for the first 39 clusters: the last at 76 s of 140 s; behind it 3.7 MB more than the tail
MANY = [1_500_000] * 70  # cues for the first 30 clusters: 26 MB more than the tail behind the last, over 5 %


def short(payloads, k):
    """subkeep's file with the Cues element cut down to its first k cue points"""
    data, starts = make_big(payloads, subs=False)
    at = data.rindex(sx.enc_id(sx.CUES))
    buf = data[at:]
    _eid, p = sx.read_id(buf, 0)
    _size, p = sx.read_size(buf, p)
    q = p
    for _ in range(k):
        _e, r = sx.read_id(buf, q)
        m, r = sx.read_size(buf, r)
        q = r + m
    out = data[:at] + sx.element(sx.CUES, buf[p:q])
    seg0 = data.index(sx.enc_id(sx.SEGMENT)) + 4 + 8
    return out[:seg0 - 8] + sx.enc_size(len(out) - seg0, 8) + out[seg0:], starts


@pytest.fixture(autouse=True)
def no_more_cues(monkeypatch):
    sx._WALKED.clear()
    monkeypatch.setattr(sx.MkvLayout, "_key_cues", lambda self, *a: [])  # the walk finds nothing behind the last cue
    yield
    sx._WALKED.clear()


def test_few_bytes_behind_the_last_cue_do_not_refuse_and_many_do(tmp_path):
    a, b = tmp_path / "a.mkv", tmp_path / "b.mkv"
    a.write_bytes(short(FEW, 39)[0])
    b.write_bytes(short(MANY, 30)[0])
    assert sx.rebuild_blockers(str(a)) is None and sx.keep_cues(str(a)) is None
    assert sx.rebuild_blockers(str(b)).startswith("video cues stop at 58 s of 140 s")
    assert sx.keep_cues(str(b)).startswith("video cues still skip")


def test_a_hole_inside_the_index_is_refused_whatever_is_behind_the_last_cue(tmp_path, monkeypatch):
    p = tmp_path / "c.mkv"
    p.write_bytes(short(FEW, 39)[0])
    real = sx.MkvLayout.vcues
    monkeypatch.setattr(sx.MkvLayout, "vcues", lambda self: real(self)[:5] + real(self)[35:39])  # 62 s skipped inside
    assert sx.rebuild_blockers(str(p)).startswith("video cue gap of")


@needs_punch
def test_the_punch_ends_at_the_last_cue_and_keeps_what_is_behind_it(tmp_path, monkeypatch):
    _probe_unknown(monkeypatch)
    data, starts = short(FEW, 39)
    e = _setup(tmp_path, data)
    try:
        r = e.offload()
        assert r.ok, r
        row = st.get(e.db, e.row["id"])
        assert starts[10] < row["punch_hi"] <= starts[38]
    finally:
        e.db.close()


@needs_punch
def test_over_the_cap_the_file_stays_whole(tmp_path, monkeypatch):
    _probe_unknown(monkeypatch)
    data, _ = short(MANY, 30)
    e = _setup(tmp_path, data)
    try:
        r = e.offload()
        assert not r.ok and open(e.lib, "rb").read() == data
    finally:
        e.db.close()


def test_a_release_that_is_not_on_disk_keeps_nothing_behind_its_last_cue(tmp_path):
    """a swap and a born import write the head and the tail only: no punch ends at the last cue there"""
    data, _ = short(FEW, 39)
    assert sx.rebuild_blockers(sx.RangeFile(lambda at, n: data[at:at + n], len(data))).startswith("video cues stop at 76 s")
    stub = tmp_path / "s.mkv"
    lay = ops.plan_layout(str(stub), len(data))
    with open(stub, "wb") as f:
        f.truncate(len(data))
        f.write(data[:lay.head_len])
        f.seek(len(data) - lay.tail_len)
        f.write(data[len(data) - lay.tail_len:])
    assert sx.rebuild_blockers(str(stub), middle=False).startswith("video cues stop at 76 s")


@needs_punch
def test_without_a_cut_at_the_last_cue_the_file_stays_whole(tmp_path, monkeypatch):
    _probe_unknown(monkeypatch)
    monkeypatch.setattr(ops, "seam_cut", lambda *a: None)  # as after a read error there: the whole middle would be punched
    data, _ = short(FEW, 39)
    e = _setup(tmp_path, data)
    try:
        r = e.offload()
        assert not r.ok and open(e.lib, "rb").read() == data
    finally:
        e.db.close()
