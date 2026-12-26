"""A file whose Matroska index stops early: the missing video cues are walked and kept (fsynced) beside the stub before the
cut is computed and the middle punched, on a first run and on a resume alike; a hole still there refuses the offload."""
import errno
import http.server
import os
import shutil
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from test_hdrkeep import _probe_unknown, _setup, needs_punch  # noqa: E402
from test_ops import Crash  # noqa: E402
from test_stitch import _track, make_mkv  # noqa: E402
from test_subkeep import make_mkv as make_big  # noqa: E402
from tiering.offload import ops, subkeep, substitute  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from tiering.offload import stitch as sx  # noqa: E402


def short_index(tmp_path, name="id1.mkv"):
    """40 clusters over 80 s, cues for the first 5 only"""
    p = str(tmp_path / name)
    make_mkv(p, n_clusters=40, cue_idx=range(5), dur=80000.0)
    return p


def walks(monkeypatch):
    n = []
    real = sx.MkvLayout._key_cues
    monkeypatch.setattr(sx.MkvLayout, "_key_cues", lambda self, *a: n.append(1) or real(self, *a))
    return n


@pytest.fixture(autouse=True)
def fresh():
    sx._WALKED.clear()  # a new process
    yield
    sx._WALKED.clear()


def test_a_donor_over_http_never_looks_for_a_side_file(tmp_path, monkeypatch):
    p = short_index(tmp_path)
    assert sx.keep_cues(p) is None
    data = open(p, "rb").read()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            lo, hi = self.headers["Range"].split("=")[1].split("-")
            body = data[int(lo):int(hi) + 1]
            self.send_response(206)
            self.send_header("Content-Range", "bytes %s-%d/%d" % (lo, int(lo) + len(body) - 1, len(data)))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/id1.mkv" % srv.server_port
    # where a side file next to this URL would be read from, were it looked for
    where = tmp_path / "cwd" / "http:" / ("127.0.0.1:%d" % srv.server_port)
    where.mkdir(parents=True)
    shutil.copy(sx.cues_path(p), where / os.path.basename(sx.cues_path(p)))
    monkeypatch.chdir(tmp_path / "cwd")
    try:
        m = sx.MkvLayout(url)
        assert len(m.vcues()) == 5
        m.f.close()
    finally:
        srv.shutdown()


def test_a_header_refusal_comes_before_the_walk_and_the_walk_is_once_per_file(tmp_path, monkeypatch):
    n = walks(monkeypatch)
    av1 = str(tmp_path / "v.mkv")
    make_mkv(av1, n_clusters=40, cue_idx=range(5), dur=80000.0,
             tracks_body=_track(1, 1, "V_AV1", w=640, h=360) + _track(2, 2, "A_OPUS", ch=2))
    assert sx.rebuild_blockers(av1) == "AV1 key frame cannot be read" and not n
    p = short_index(tmp_path)
    assert sx.rebuild_blockers(p) is None and sx.rebuild_blockers(p) is None and sx.keep_cues(p) is None
    assert len(n) == 1


def test_a_stop_ends_the_walk_and_a_failed_walk_is_not_remembered(tmp_path, monkeypatch):
    p = short_index(tmp_path)
    substitute.STOP.set()
    try:
        assert sx.rebuild_blockers(p) == "video cues stop at 8 s of 80 s"
    finally:
        substitute.STOP.clear()
    assert sx.rebuild_blockers(p) is None
    assert sx.keep_cues(p, stop=lambda: True) is None  # the walk is remembered: nothing left to read
    sx._WALKED.clear()
    os.unlink(sx.cues_path(p))
    assert sx.keep_cues(p, stop=lambda: True) == "video cues not kept: Unsupported"
    assert not os.path.exists(sx.cues_path(p))


def test_a_read_error_in_the_walk_refuses_and_keeps_nothing(tmp_path, monkeypatch):
    p = short_index(tmp_path)

    def eio(self, *a):
        raise OSError(errno.EIO, "boom")
    monkeypatch.setattr(sx.MkvLayout, "_key_cues", eio)
    assert sx.keep_cues(p) == "video cues not kept: OSError" and not os.path.exists(sx.cues_path(p))
    assert sx.rebuild_blockers(p) == "video cues stop at 8 s of 80 s"


def test_a_stub_that_cannot_be_opened_refuses(tmp_path):
    assert sx.keep_cues(str(tmp_path / "gone.mkv")) == "video cues not kept: FileNotFoundError"


def test_a_hole_that_is_still_there_after_the_walk_refuses(tmp_path, monkeypatch):
    p = short_index(tmp_path)
    monkeypatch.setattr(sx.MkvLayout, "_key_cues", lambda self, *a: [])
    assert sx.keep_cues(p) == "video cues still skip 72 s after the walk" and not os.path.exists(sx.cues_path(p))


def test_the_walk_reads_at_idle_disk_priority_and_hands_it_back(tmp_path, monkeypatch):
    p = short_index(tmp_path)
    calls = []
    monkeypatch.setattr(sx.shutil, "which", lambda n: "/x/ionice")
    monkeypatch.setattr(sx.subprocess, "run", lambda c, **k: calls.append(c))
    assert sx.keep_cues(p) is None
    assert [c[1:4] for c in calls] == [["-c", "3", "-p"], ["-c", "2", "-n"]] and calls[0][-1] == calls[1][-1]


def big_short_index(n=70, k=10):
    """subkeep's 1 MB-cluster file (140 s) with the Cues element cut down to its first k cue points"""
    data, starts = make_big([1_000_000] * n, subs=False)
    at = data.rindex(sx.enc_id(sx.CUES))
    buf = data[at:]
    _eid, p = sx.read_id(buf, 0)
    _size, p = sx.read_size(buf, p)
    q = p
    for _ in range(k):  # the end of the k-th cue point
        _e, r = sx.read_id(buf, q)
        m, r = sx.read_size(buf, r)
        q = r + m
    out = data[:at] + sx.element(sx.CUES, buf[p:q])
    seg0 = data.index(sx.enc_id(sx.SEGMENT)) + 4 + 8
    return out[:seg0 - 8] + sx.enc_size(len(out) - seg0, 8) + out[seg0:], starts


def _env(tmp_path, monkeypatch):
    _probe_unknown(monkeypatch)
    data, starts = big_short_index()
    return _setup(tmp_path, data), starts


def _watch_punch(monkeypatch, seen):
    real = ops.punch_hole

    def punch(fd, off, n):
        seen.append(os.path.exists(sx.cues_path(seen[0])))  # the record is on disk at the moment of the punch
        return real(fd, off, n)
    monkeypatch.setattr(ops, "punch_hole", punch)


@needs_punch
@pytest.mark.parametrize("resume", [False, True])
def test_the_record_is_written_before_the_punch_and_the_cut_comes_from_it(tmp_path, monkeypatch, resume):
    e, starts = _env(tmp_path, monkeypatch)
    seen = [e.stub]
    _watch_punch(monkeypatch, seen)
    try:
        if resume:
            with pytest.raises(Crash):
                e.offload(after_step=e.hook(crash_at=2))
            sx._WALKED.clear()  # a new process: no result in memory
            assert not os.path.exists(sx.cues_path(e.stub))
        r = e.offload()
        assert r.ok, r
        row = st.get(e.db, e.row["id"])
        assert seen[1:] and all(seen[1:])
        assert row["punch_hi"] > starts[10] and row["punch_lo"] in starts and row["punch_hi"] in starts  # the whole middle
        assert len(sx.MkvLayout(e.stub).vcues()) == 70  # the punched stub reads its cues from the record
        subkeep.remove(e.stub, e.row["id"])
        assert not os.path.exists(sx.cues_path(e.stub))
    finally:
        e.db.close()


@needs_punch
def test_a_walk_that_fails_leaves_the_file_whole(tmp_path, monkeypatch):
    e, _starts = _env(tmp_path, monkeypatch)
    monkeypatch.setattr(sx.MkvLayout, "_key_cues", lambda self, *a: (_ for _ in ()).throw(OSError(errno.EIO, "boom")))
    seen = [e.stub]
    _watch_punch(monkeypatch, seen)
    try:
        r = e.offload()
        assert not r.ok and seen == [e.stub]
        assert os.path.getsize(e.lib) == len(e.data) and open(e.lib, "rb").read() == e.data
        assert not os.path.exists(sx.cues_path(e.stub))
    finally:
        e.db.close()
