"""One read instead of two on the suite's own media fixtures: the real plan, taps, keep_cues and commit,
the one-read way and the two-read way give the same manifest, chunk list, kept files and cues."""
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_hdrkeep as H  # noqa: E402
from test_offload_avi_shapes import make_mp4  # noqa: E402
from test_ops import MTIME_NS, ID, Env, _punch_supported  # noqa: E402
from test_subkeep import make_mkv  # noqa: E402

from tiering.offload import ops, qualify  # noqa: E402
from tiering.offload import state as st  # noqa: E402

pytestmark = pytest.mark.skipif(not _punch_supported(), reason="filesystem does not support PUNCH_HOLE")
PAR2 = {"vols": [], "slice": None, "descs": []}


def env_of(root, data):
    root.mkdir()
    e = Env(root, size=1 << 20)
    with open(e.lib, "wb") as f:
        f.write(data)
    os.utime(e.lib, ns=(MTIME_NS, MTIME_NS))
    e.data, e.sha = data, hashlib.sha256(data).hexdigest()
    e.row["sha256"] = e.sha
    st.upsert(e.db, e.row)
    return e


def result(e):
    m = json.load(open(e.manifest))
    m.pop("stub_path")
    side = {n: open(os.path.join(os.path.dirname(e.stub), n), "rb").read()
            for n in sorted(os.listdir(os.path.dirname(e.stub))) if n != os.path.basename(e.stub)}
    row = st.get(e.db, ID)
    return m, open(e.chunks, "rb").read(), side, {k: row[k] for k in (
        "head_b3", "tail_b3", "punch_lo", "punch_hi", "seams_b3", "mtime_ns")}


def both_ways(tmp_path, monkeypatch, data, expect, rescan=False):
    a, b = env_of(tmp_path / "a", data), env_of(tmp_path / "b", data)
    try:
        assert a.offload().ok
        want = result(a)
        ps = ops.prescan_open(ID, b.lib, len(data), 0.20, stub_root=str(b.root / "stubs"))
        assert ps is not None
        assert qualify.hash_local_par2(b.lib, len(data), PAR2, sink=ps) == (b.sha, "ok")
        calls, real = [], ops._scan
        monkeypatch.setattr(ops, "_scan", lambda *a, **k: calls.append(1) or real(*a, **k))
        assert b.offload().ok
        assert calls == ([1] if rescan else []), "the file was read a second time" if calls else "it was scanned anyway"
        got = result(b)
        ops.prescan_drop(ID)
        assert got == want
        assert expect(want[2]), sorted(want[2])
    finally:
        a.db.close()
        b.db.close()
        ops._PRESCANS.clear()


def test_mkv_with_subtitles_and_audio(tmp_path, monkeypatch):
    data, _ = make_mkv([1_000_000] * 70)
    both_ways(tmp_path, monkeypatch, data, lambda s: f".subs-{ID}" in s and f".ahash-{ID}" in s)


def test_mkv_hdr10(tmp_path, monkeypatch):
    H._probe_unknown(monkeypatch)
    data, _ = make_mkv([1_000_000] * 70, video=H.video, vtracks=(4,), subs=False)
    both_ways(tmp_path, monkeypatch, data, lambda s: f".hdrm-{ID}" in s and f".ahash-{ID}" in s)


def test_mp4_with_hdr_nals(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "_hdr_plan", H._mp4_hdr_plan())
    (tmp_path / "x").mkdir()
    data = make_mp4(str(tmp_path / "x" / "f.mp4"), 1, rpu=H.RPU_MP4)
    both_ways(tmp_path, monkeypatch, data, lambda s: f".subs-{ID}" in s and f".hdrm-{ID}" in s)


def test_mp4_plain(tmp_path, monkeypatch):
    (tmp_path / "x").mkdir()
    data = make_mp4(str(tmp_path / "x" / "f.mp4"), 1)
    both_ways(tmp_path, monkeypatch, data, lambda s: f".subs-{ID}" in s)


def test_mkv_with_a_short_index_is_scanned_again_because_its_cut_comes_from_the_kept_cues(tmp_path, monkeypatch):
    from test_short_index_offload import big_short_index
    from tiering.offload import stitch as sx
    H._probe_unknown(monkeypatch)
    sx._WALKED.clear()
    data, _ = big_short_index()
    both_ways(tmp_path, monkeypatch, data, lambda s: ".cues-" + ID in s and f".ahash-{ID}" in s,
              rescan=True)  # the plan made from L (no cues yet) differs from the one made from the stub
