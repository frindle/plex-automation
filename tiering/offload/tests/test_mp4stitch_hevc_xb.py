"""mp4stitch: ExtBRC for HEVC Main 10 (budget with the donor's NAL units, start-QP floor, auto choice, fallback). Pure Python."""
import os
import sys
import threading
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from tiering.offload import mp4stitch as m4  # noqa: E402
from tiering.offload import stitch as st  # noqa: E402

SLOTS = (300, 220, 160, 100, 80, 220, 160)
RANKS = [0, 4, 2, 1, 3, 6, 5]


def _S(codec, **kw):
    return SimpleNamespace(vt={"codec": codec}, keep_ps=b"", meta=[], rpus={}, **kw)


def test_budget_of_an_avc_picture_is_as_before():
    assert m4._budget(_S(m4.AVC), 1, 100, 1) == 100 - m4.FILL_MIN[m4.AVC] - 3
    assert m4._budget(_S(m4.AVC), 0, 100, 0) == 100 - m4.FILL_MIN[m4.AVC] - 3 - 2


def test_budget_of_an_hevc_picture_leaves_room_for_the_donors_sei_and_rpu():
    S = _S(m4.HEVC)
    S.meta, S.rpus = [b"s" * 10], {5: [b"r" * 30]}
    assert m4._budget(S, 1, 200, 5) == 200 - m4.FILL_MIN[m4.HEVC] - 3 - 14 - 34
    assert m4._budget(S, 1, 200, 6) == 200 - m4.FILL_MIN[m4.HEVC] - 3 - 14  # no RPU of its own
    assert m4._budget(S, 1, 20, 5) == 1


def _hevc_gop(tmp_path, monkeypatch, model=None, fail=None, size=lambda q, j, t: 70):
    """seven HEVC frames through a fake qsvenc; returns (report, calls, S)"""
    lay = SimpleNamespace(cts=[r * 1000 for r in RANKS], syncset={0}, sizes=list(SLOTS), timescale=24000)
    S = SimpleNamespace(ivs=[{"s": 0, "e": 7}], orig=lay, vt={"codec": m4.HEVC}, lock=threading.Lock(), qp_seed={}, clk=0, voff=0, fr_r=24,
                        vfr=False, work=str(tmp_path), v={"pix_fmt": "yuv420p10le", "w": 2, "h": 2}, orig_ps=[], pid=None, share_x=[],
                        keep_ps=b"", gpu=True, qsv=(3, 2), extbrc=True, nal=None, qp_model=model or {}, meta=[], rpus={}, sps_shared=None)
    calls = []
    monkeypatch.setattr(m4, "REFINE_X", 1e-6)
    monkeypatch.setattr(m4, "_dec_cmd", lambda S, ss, n, fps, pad, raw: raw)
    monkeypatch.setattr(m4, "_spool", lambda dec, raw, nf, fsz, err: open(raw, "wb").write(b"x"))
    monkeypatch.setattr(m4, "_qsvenc_cmd", lambda S, lst, es, bf, reorder, raw, fps: [lst, es, "src=" + raw])
    monkeypatch.setattr(m4, "_gpu_aus_why", lambda *a: None)

    def run_one(enc, err):
        rows = [x.split() for x in open(enc[0])]
        calls.append(rows)
        if len(rows[0]) == 5 and fail:
            raise st.ToolError("qsvenc exited 1")
        with open(enc[1], "wb") as f:
            for j, row in enumerate(rows):
                t = row[1]
                n = size(int(row[2]), j, t)
                f.write(b"\0\0\0\1" + (b"\x26\x01" if t == "I" else b"\x02\x01") + b"\x80" + b"\x11" * (n - 7))
        if len(rows[0]) == 5:
            open(enc[1] + ".fr", "w").writelines("%d 70 %s 0 0\n" % (j, r[2]) for j, r in enumerate(rows))
    monkeypatch.setattr(m4, "_run_one", run_one)
    out, rep = m4._encode_gop(S, 0)
    return rep, calls, S


def test_hevc_gop_starts_every_picture_at_the_qp_floor_without_a_model(tmp_path, monkeypatch):
    rep, calls, S = _hevc_gop(tmp_path, monkeypatch)
    assert rep["extbrc"] == 1 and len(calls) == 1
    assert {int(r[2]) for r in calls[0]} == {m4.XB_HEVC_QPMIN}


def test_hevc_gop_with_a_model_starts_under_it_but_never_under_the_floor(tmp_path, monkeypatch):
    rep, calls, S = _hevc_gop(tmp_path, monkeypatch, model={t: (3.0, 0.0) for t in "IPBb"})  # the model says QP 3: floor 16 holds
    assert {int(r[2]) for r in calls[0]} == {m4.XB_HEVC_QPMIN}
    rep, calls, S = _hevc_gop(tmp_path, monkeypatch, model={t: (30.0, 0.0) for t in "IPBb"})
    assert {int(r[2]) for r in calls[0]} == {30 - m4.XB_START}


def test_a_failing_hevc_extbrc_call_falls_back_to_plain_qp_and_three_fails_turn_it_off(tmp_path, monkeypatch):
    rep, calls, S = _hevc_gop(tmp_path, monkeypatch, fail=True)
    assert rep["extbrc"] == 0 and S.xb_fail == 1 and S.extbrc and len(calls) >= 2 and len(calls[-1][0]) == 4
    S.xb_fail = m4.XB_FAILS - 1
    m4._encode_gop(S, 0)
    assert not S.extbrc


@pytest.mark.parametrize("codec,pf,want", [(m4.AVC, "yuv420p", True), (m4.HEVC, "yuv420p10le", True), (m4.HEVC, "yuv420p", False), (m4.AVC, "yuv420p10le", False)])
def test_auto_chooses_extbrc_for_avc_8_bit_and_hevc_main10(codec, pf, want):
    assert m4._xb_auto(codec, pf) is want
