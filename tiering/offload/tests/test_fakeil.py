"""Fake-interlaced H.264 (stitch.fake_il_*): our SPS, slice headers and picture timing SEI on small synthetic bitstreams.
Pure Python, no ffmpeg."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from tiering.offload import stitch as st  # noqa: E402


def _ue(k):
    v, n = st._ue(k)
    return format(v, "0%db" % n)


def _rbsp(bits):
    bits += "1"
    return int(bits + "0" * (-len(bits) % 8), 2).to_bytes((len(bits) + 7) // 8, "big")


def _sps(rows=4, crop=(0, 0, 0, 2), vui="plain", d8=1, rate=5):
    b = _ue(0) + _ue(1) + _ue(0) + _ue(0) + "00"  # id, 4:2:0, 8 bit, no qpprime, no scaling matrix
    b += _ue(0) + _ue(0) + _ue(0) + _ue(1) + "0"  # frame_num 4 bits, poc type 0 of 4 bits, 1 reference, no gaps
    b += _ue(1) + _ue(rows - 1) + "1" + str(d8)  # 2 macroblocks wide, frame_mbs_only, direct_8x8_inference
    b += "1" + "".join(_ue(c) for c in crop) if crop else "0"
    if vui is None:
        b += "0"
    elif vui == "plain":  # no aspect, overscan, signal, chroma, timing, HRD, pic_struct; a restriction with reorder 2
        b += "1" + "0" * 8 + "1" + "1" + _ue(0) * 4 + _ue(2) + _ue(3)
    else:  # an HRD
        b += "1" + "0" * 5 + "1" + _ue(0) + "0" * 8 + _ue(rate) + _ue(rate) + "0" + "0" * 20 + "0" + "0" + "0" + "0"
    return bytes([0x67, 100, 0, 40]) + _rbsp(b)


def _fields(nal):
    """(frame_mbs_only, mbaff, map unit rows - 1, direct_8x8, crop, pic_struct_present) of an SPS"""
    r = st.Bits(st._unesc(nal[1:]))
    r.u(24)
    r.ue(), r.ue(), r.ue(), r.ue(), r.u(2)
    r.ue(), r.ue(), r.ue(), r.ue(), r.u(1)
    r.ue()
    rows = r.ue()
    fmo = r.u(1)
    mbaff = 0 if fmo else r.u(1)
    d8 = r.u(1)
    crop = [r.ue() for _ in range(4)] if r.u(1) else None
    ps = None
    if r.u(1):
        st._h264_vui_reorder(r)
        r.i = r.ps_at
        ps = r.u(1)
    return fmo, mbaff, rows, d8, crop, ps


def test_sps_is_interlaced_not_mbaff_and_every_height_halves():
    for vui in (None, "plain"):
        fmo, mbaff, rows, d8, crop, ps = _fields(st.fake_il_sps(_sps(rows=68, crop=(0, 0, 0, 4), vui=vui)))
        assert (fmo, mbaff, rows, d8, crop, ps) == (0, 0, 33, 1, [0, 0, 0, 2], 1)
    out = st.fake_il_sps(_sps())
    assert out[:4] == bytes([0x67, 100, 0, 40])
    assert st.h264_sps_info(out)["frame_mbs_only"] == 0
    assert st.h264_sps_info(out)["reorder"] == 2  # the VUI's restriction is kept
    assert _fields(st.fake_il_sps(_sps(crop=None)))[4] is None


def test_sps_that_cannot_be_made_interlaced_is_refused():
    for bad in (_sps(rows=5), _sps(crop=(0, 0, 0, 1)), _sps(d8=0)):
        with pytest.raises(st.ToolError):
            st.fake_il_sps(bad)


def test_an_hrd_is_dropped_and_the_vui_still_reads():
    out = st.fake_il_sps(_sps(vui="hrd"))
    assert st.h264_sps_info(out)["frame_mbs_only"] == 0
    assert _fields(out)[5] == 1


SPS = {"fn_bits": 4, "poc_type": 0, "poc_bits": 4}


def _pps(cabac, dbk=1):
    return bytes([0x68]) + _rbsp(_ue(0) + _ue(0) + str(cabac) + "0" + _ue(0) + _ue(0) + _ue(0) + "0" + "00" + "1" * 3
                                 + str(dbk) + "0" + "0")


def _slice(idr, cabac, data, dbk=1):
    """(nal, header bits) of a one-slice picture followed by data (CAVLC: bits, CABAC: bytes after the alignment)"""
    h = _ue(0) + _ue(7 if idr else 5) + _ue(0) + "0011"  # first_mb, slice_type, pps id, frame_num
    if idr:
        h += _ue(0) + "0101" + "00"  # idr_pic_id, poc lsb, marking flags
    else:
        h += "0110" + "000" + (_ue(0) if cabac else "")  # poc lsb, no ref override, no list change, no mmco, cabac_init_idc
    h += "1" + (_ue(1) if dbk else "")  # slice_qp_delta 0, disable_deblocking_filter_idc 1
    body = h + data if not cabac else h
    nal = 0x65 if idr else 0x41
    if not cabac:
        return bytes([nal]) + _rbsp(body), h
    pad = "1" * (-len(h) % 8)
    return bytes([nal]) + int(h + pad, 2).to_bytes((len(h) + len(pad)) // 8, "big") + bytes.fromhex(data), h


@pytest.mark.parametrize("idr", [True, False])
def test_cavlc_slice_gets_field_pic_flag_0_and_the_rest_moves_one_bit(idr):
    data = "1011" * 7 + "0" * 24  # a run of zero bits that needs an emulation prevention byte
    nal, h = _slice(idr, 0, data)
    pps = st.fake_il_pps(_pps(0))
    out = st.fake_il_slice(nal, SPS, pps)
    assert pps["cabac"] == 0
    r = st.Bits(st._unesc(out[1:]))
    ins = len(_ue(0)) + len(_ue(7 if idr else 5)) + len(_ue(0)) + 4
    assert r.u(ins) == int(h[:ins], 2) and r.u(1) == 0
    rest = h[ins:] + data
    assert [r.u(1) for _ in range(len(rest))] == [int(c) for c in rest]


@pytest.mark.parametrize("idr", [True, False])
@pytest.mark.parametrize("dbk", [0, 1])
def test_cabac_slice_realigns_its_data(idr, dbk):
    tail = "ABCD00FF12"
    nal, h = _slice(idr, 1, tail, dbk)
    pps = st.fake_il_pps(_pps(1, dbk))
    out = st.fake_il_slice(nal, SPS, pps)
    rb = st._unesc(out[1:])
    n = len(h) + 1
    assert len(rb) == (n + 7) // 8 + len(tail) // 2 and rb[(n + 7) // 8:] == bytes.fromhex(tail)
    r = st.Bits(rb)
    ins = len(_ue(0)) + len(_ue(7 if idr else 5)) + len(_ue(0)) + 4
    assert r.u(ins) == int(h[:ins], 2) and r.u(1) == 0
    assert r.u(len(h) - ins) == int(h[ins:], 2)
    assert r.u(-n % 8) == (1 << (-n % 8)) - 1  # cabac_alignment_one_bit


def test_slice_with_weights_is_refused():
    nal, _ = _slice(False, 0, "1010")
    with pytest.raises(st.ToolError):
        st.fake_il_slice(nal, SPS, dict(st.fake_il_pps(_pps(0)), weighted=1))


def test_access_unit_gets_one_timing_sei_before_its_first_slice():
    a, _ = _slice(True, 0, "1010")
    b, _ = _slice(False, 0, "0110")
    pps = st.fake_il_pps(_pps(0))
    au = st.length_prefixed([bytes([0x09, 0xF0]), bytes([0x06, 0x00, 0x01, 0x00]), a, b], 4)  # an encoder SEI goes
    for tff, byte in ((True, 0x32), (False, 0x42)):
        out = list(st.split_nals(st.fake_il_au(au, 4, SPS, pps, tff), 4))
        assert [x[0] & 0x1F for x in out] == [9, 6, 5, 1]
        assert out[1] == bytes([0x06, 0x01, 0x01, byte, 0x80])  # payload 1, 1 byte: pic_struct, two clock flags, align


def test_field_order_picks_pic_struct_and_progressive_content_stays_progressive():
    interlaced, frame = {"frame_mbs_only": 0}, {"frame_mbs_only": 1}
    assert [st.fake_il_order(interlaced, f) for f in ("tt", "bt", "bb", "tb", "progressive", None)] \
        == [True, True, False, False, None, None]
    assert st.fake_il_order(frame, "tt") is None and st.fake_il_order({}, "tt") is None


def test_an_sps_inside_the_access_unit_is_made_interlaced_too():
    a, _ = _slice(True, 0, "1010")
    au = st.length_prefixed([_sps(), _pps(0), a], 4)
    out = list(st.split_nals(st.fake_il_au(au, 4, SPS, st.fake_il_pps(_pps(0)), True), 4))
    assert [x[0] & 0x1F for x in out] == [7, 8, 6, 5]
    assert st.h264_sps_info(out[0])["frame_mbs_only"] == 0


def test_field_pairs_fold_to_frames_and_frames_stay():
    from tiering.offload import stitch as st
    ms = [i * 20 for i in range(10)]  # 50 packets a second: fields
    assert st.field_frames(ms, [0, 80], 1_000_000) == ms[0::2]
    fr = [i * 40 for i in range(10)]  # 25 packets a second: frames
    assert st.field_frames(fr, [0], 1_000_000) == fr
    with pytest.raises(st.ToolError):
        st.field_frames(ms[:9], [0], 1_000_000)
    with pytest.raises(st.ToolError):
        st.field_frames(ms, [20], 1_000_000)


def test_every_key_frame_of_a_fake_interlaced_stretch_carries_the_same_sets_whatever_encode_wrote_it(monkeypatch):
    from types import SimpleNamespace
    avc, base = "V_MPEG4/ISO/AVC", bytes([1, 100, 0, 40, 0xFF])
    bp, pt = bytes([0x06, 0x00, 0x01, 0xA0, 0x80]), bytes([0x06, 0x01, 0x01, 0x10, 0x80])  # buffering period, timing
    sl, _ = _slice(True, 0, "1010")
    S = SimpleNamespace(vt={"codec": avc}, nal_len=4, keep_ps=b"", pid={"sps": 1, "pps": 15}, meta=[], v={"fake_il": True})
    keys = []
    for rate in (5, 9000):  # two encodes at other rates: only the HRD of their SPS differs
        sets = [_sps(vui="hrd", rate=rate), _pps(0)]
        pk = [(1, 0.0, True, st.length_prefixed(sets + [bp, pt, sl], 4), None)]
        m2 = SimpleNamespace(tracks={1: {"private": st.cp_with_sets(avc, base, sets)}}, vtrack=1)
        monkeypatch.setattr(st, "read_stream", lambda path, m2=m2, pk=pk: (m2, pk))
        (_t, _k, data), = st.vpackets(S, "x", [0])
        keys.append(list(st.split_nals(data, 4)))
    assert keys[0][:2] == keys[1][:2] and [x[0] & 0x1F for x in keys[0]] == [7, 8, 6, 5]  # sets, then only our own timing SEI
