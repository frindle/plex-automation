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


def test_budget_of_an_avc_picture():
    assert m4._budget(_S(m4.AVC), 1, 100, 1) == 100 - m4.FILL_MIN[m4.AVC] - 3
    assert m4._budget(_S(m4.AVC), 0, 100, 0) == 100 - m4.FILL_MIN[m4.AVC] - 3 - 2 - m4.PPS_ROOM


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
        if len(rows[0]) == 5 and fail and (fail is True or sum(len(c[0]) == 5 for c in calls) > fail):  # fail: always, or after that many ExtBRC calls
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


def test_the_plain_qp_fallback_after_an_extbrc_failure_does_not_start_at_the_extbrc_floor(tmp_path, monkeypatch):
    rep, calls, S = _hevc_gop(tmp_path, monkeypatch, fail=True)
    plain = [c for c in calls if len(c[0]) == 4]
    assert plain and m4.XB_HEVC_QPMIN not in {int(r[2]) for r in plain[0]}


def test_the_plain_qp_fallback_after_a_later_extbrc_pass_fails_keeps_the_qps_the_earlier_pass_fitted(tmp_path, monkeypatch):
    rep, calls, S = _hevc_gop(tmp_path, monkeypatch, fail=1, size=lambda q, j, t: 400 if q == m4.XB_HEVC_QPMIN else 70)  # pass 0 runs over at the floor and fits, pass 1 fails
    plain = [c for c in calls if len(c[0]) == 4]

    def q(c):
        return [r[2] for r in c]

    assert plain and q(plain[0]) == q(calls[1]) != q(calls[0])  # the failed pass 1 ran on the table pass 0 fitted: plain CQP goes on from it


@pytest.mark.parametrize("codec,pf,want", [(m4.AVC, "yuv420p", True), (m4.HEVC, "yuv420p10le", True), (m4.HEVC, "yuv420p", False), (m4.AVC, "yuv420p10le", False)])
def test_auto_chooses_extbrc_for_avc_8_bit_and_hevc_main10(codec, pf, want):
    assert m4._xb_auto(codec, pf) is want


# ---- nal= for HEVC: the replacement's own samples to qsvenc as Annex B

V10 = {"pix_fmt": "yuv420p10le", "fps": "24", "w": 64, "h": 32}
VT = {"w": 64, "h": 32}
RV = {"codec_name": "hevc", "pix_fmt": "yuv420p10le", "width": 64, "height": 32}


def _hvcc(sets):
    cp = bytearray(b"\x01" + b"\0" * 20 + b"\x03") + bytes([len(sets)])  # 22 bytes (length size 4 at 21), the array count at 22
    for t, x in sets:
        cp += bytes([t]) + (1).to_bytes(2, "big") + len(x).to_bytes(2, "big") + x
    return bytes(cp)


def _fake_layout(monkeypatch, codec=m4.HEVC, n=6):
    sets = [(32, b"\x40\x01v"), (33, b"\x42\x01s"), (34, b"\x44\x01p")]
    samples = []
    for i in range(n):  # sample 0 and 3 are IDR (19) and CRA (21); the rest TRAIL_R (1); every one has an RPU (62)
        typ = {0: 19, 3: 21}.get(i, 1)
        nals = [bytes([typ << 1, 1]) + bytes([0x80, i]), bytes([62 << 1, 1]) + b"rpu", bytes([36 << 1, 1]), bytes([1 << 1, 9]) + b"l1"]  # an RPU, an end of sequence, a slice of layer 1
        samples.append(b"".join(len(x).to_bytes(4, "big") + x for x in nals))
    offs = [sum(len(x) for x in samples[:i]) for i in range(n)]
    blob = b"".join(samples)
    lay = SimpleNamespace(tracks={1: {"codec": codec, "entries": 1, "private": _hvcc(sets)}}, vtrack=1, timescale=1000, cts=None, dts=None, offs=offs, sizes=[len(x) for x in samples], sync=[0, 3],
                          _read=lambda o, k: blob[o:o + k], f=SimpleNamespace(close=lambda: None))
    lay.dts = [i * 1000 / 24 for i in range(n)]
    lay.cts = list(lay.dts)
    monkeypatch.setattr(m4, "Mp4Layout", lambda path: lay)
    monkeypatch.setattr(m4, "_clock", lambda path, lay, i: 0.0)
    return lay


def test_nal_plan_takes_an_hevc_10_bit_replacement_and_refuses_the_rest(monkeypatch):
    _fake_layout(monkeypatch)
    R, why = m4._nal_plan("r.mp4", RV, V10, False, VT, 0.0, 0.0, {})
    assert why is None and R.codec == m4.HEVC and [x[0] >> 1 & 63 for x in R.ps] == [32, 33, 34] and R.nl == 4
    for rv, v, vt, want in [
        (dict(RV, pix_fmt="yuv420p"), V10, VT, "replacement is hevc yuv420p"),  # 8-bit into a Main 10 rebuild
        (dict(RV, codec_name="av1"), V10, VT, "replacement is av1"),
        (RV, dict(V10, post_vf="tonemap"), VT, "needs a filter"),
        (RV, V10, {"w": 64, "h": 30}, "another size"),
    ]:
        assert want in m4._nal_plan("r.mp4", rv, v, False, vt, 0.0, 0.0, {})[1]
    assert "another frame rate" in m4._nal_plan("r.mp4", RV, dict(V10, fps="30"), False, VT, 0.0, 0.0, {})[1]


def test_nal_plan_refuses_an_avc_track_under_an_hevc_replacement_stream(monkeypatch):
    _fake_layout(monkeypatch, codec=m4.AVC)
    assert "not one plain HEVC track" in m4._nal_plan("r.mp4", RV, V10, False, VT, 0.0, 0.0, {})[1]


def test_cut_nal_starts_an_hevc_gop_at_an_idr_not_a_cra_and_leaves_the_rpu_out(tmp_path, monkeypatch):
    lay = _fake_layout(monkeypatch)
    R, _ = m4._nal_plan("r.mp4", RV, V10, False, VT, 0.0, 0.0, {})
    S = SimpleNamespace(nal=R, ivs=[{"s": 4, "e": 6}], orig=SimpleNamespace(cts=lay.cts, timescale=1000), clk=0.0, voff=0.0, fr_r=24,
                        v={"fps": "24", "w": 64, "h": 32})  # the GOP shows samples 4 and 5: the CRA at 3 is no start, the IDR at 0 is
    path, pre, npic = m4._cut_nal(S, 0, str(tmp_path / "g.nal"))
    assert (pre, npic) == (4, 6)
    data = open(path, "rb").read()
    nals = [x for x in data.split(b"\0\0\0\1") if x]
    types = [x[0] >> 1 & 63 for x in nals]
    assert types[:3] == [32, 33, 34] and 62 not in types and types[3] == 19 and types.count(19) == 1 and len(nals) == 3 + 6 and 36 not in types
