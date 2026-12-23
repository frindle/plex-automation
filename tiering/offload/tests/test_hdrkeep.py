"""HDR keep: the offload keeps the original's own per-picture HDR10+ SEI and Dolby Vision RPU NALs of the punched range
beside the stub (subkeep.HdrTap / Mp4HdrTap); a rebuild gives each rebuilt picture the original's values for its display
time, ahead of the donor's and of the repeated fallback. A failure to keep never stops an offload."""
import hashlib
import logging
import os
import sys
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from test_dv7 import MEL  # noqa: E402
from test_offload_avi_shapes import make_mp4  # noqa: E402
from test_ops import MTIME_NS, Env, _punch_supported  # noqa: E402
from test_stitch import _donor, _dv, _stretch  # noqa: E402
from test_subkeep import MIB, SHA, make_mkv  # noqa: E402
from tiering.offload import dvrpu, mp4stitch, ops, subkeep  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from tiering.offload import stitch as sx  # noqa: E402

needs_punch = pytest.mark.skipif(not _punch_supported(), reason="filesystem does not support PUNCH_HOLE")
HP = lambda v: bytes([39 << 1, 1, 4, 0x20]) + sx.HDR10P + b"scene-%03d" % v  # noqa: E731
RPU = lambda v: bytes([62 << 1, 1, 0x19, v % 251, v // 251, 7])  # noqa: E731
SLICE = bytes([1 << 1, 1, 9, 9, 9])
PER = 8  # pictures per cluster
ORDER = [0, 3, 1, 2, 7, 4, 5, 6]  # decode order of a cluster's pictures (B reordering): the display slot of each block


def scene(i, o):
    return (i * PER + o) // 10  # a scene change falls inside most clusters


def pic_nals(tr, i, o):
    """the HDR NALs of picture o (display slot) of cluster i on track tr; None: it carries none"""
    if tr == 1:
        return None if (i * PER + o) % 13 == 5 else [HP(scene(i, o))] + ([RPU(scene(i, o))] if i % 2 else [])
    return [RPU(i * PER + o)]  # track 4: a Dolby Vision RPU track, a new RPU on every picture


def video(i, n):
    out = []
    for o in ORDER:
        for tr in (1, 4):
            nals = pic_nals(tr, i, o)
            body = ([SLICE + bytes(n // PER)] if tr == 1 else [bytes([1 << 1, 1, 7])]) + (nals or [])
            out.append((tr, o * 40, sx.length_prefixed(body, 4)))
    return out


def mkv(n=14):
    return make_mkv([30_000] * n, video=video, vtracks=(4,), subs=False)


def feed(tap, data, step=MIB, skip=0):
    for off in range(skip, len(data), step):
        tap.feed(off, data[off:off + step])


def hdr_keep(tmp_path, data, lo, hi, step=MIB, skip=0):
    p = str(tmp_path / ".hdrm-x")
    tap = subkeep.HdrTap(lo, hi, {1: 4, 4: 4}, p)
    try:
        feed(tap, data, step, skip)
        return p, tap.commit(SHA)
    finally:
        tap.close()


def truth(starts, i0, i1, tr):
    return {i * 2000 + o * 40: pic_nals(tr, i, o) for i in range(i0, i1) for o in range(PER) if pic_nals(tr, i, o)}


@pytest.mark.parametrize("step", [MIB, 4099])
def test_every_picture_gets_back_exactly_its_own_nals_by_display_time_from_a_sub_range(tmp_path, step):
    data, starts = mkv()
    p, kept = hdr_keep(tmp_path, data, starts[2], starts[10], step)
    assert "error" not in kept and kept["records"] == sum(len(truth(starts, 2, 10, t)) for t in (1, 4))
    assert not os.path.exists(p + ".tmp")
    for a, b in ((2, 10), (4, 7), (9, 10)):  # a rebuild of [A, B) loads its own clusters only
        hdrm = subkeep.load(p, starts[a], starts[b], SHA)
        for tr in (1, 4):
            want = truth(starts, a, b, tr)
            ticks = {t: t for i in range(a, b) for t in (i * 2000 + o * 40 for o in range(PER))}
            got = sx.kept_meta(hdrm, tr, ticks)
            assert got.keys() == ticks.keys() and {k: got[k] for k in want} == want  # the rest take the nearest


def test_a_repeat_costs_a_header_only_and_a_scene_change_writes_its_data_again(tmp_path):
    data, starts = mkv()
    p, kept = hdr_keep(tmp_path, data, starts[0], starts[12])
    recs = subkeep.load(p, starts[0], starts[12], SHA)[1]
    plus = [d for _p, tr, _t, _du, d in recs if tr == 1]
    assert len(set(plus)) < len(plus)  # equal pictures share the previous record's bytes
    naive = sum(len(d) for _p, _tr, _t, _du, d in recs)
    assert os.path.getsize(p) < naive + len(recs) * 30 - 100  # the file holds each distinct run once


def test_a_file_kept_for_another_original_or_not_covering_the_range_is_refused(tmp_path):
    data, starts = mkv()
    p, _ = hdr_keep(tmp_path, data, starts[2], starts[10])
    with pytest.raises(ValueError, match="another file"):
        subkeep.load(p, starts[2], starts[10], "cd" * 32)
    with pytest.raises(ValueError, match="does not cover"):
        subkeep.load(p, starts[1], starts[10], SHA)


def test_a_read_that_skips_bytes_or_ends_early_keeps_nothing(tmp_path):
    data, starts = mkv()
    p, kept = hdr_keep(tmp_path, data, starts[2], starts[10], skip=starts[2] + 5000)
    assert "error" in kept and not os.path.exists(p) and not os.path.exists(p + ".tmp")
    p, kept = hdr_keep(tmp_path, data[:starts[6]], starts[2], starts[10])
    assert "error" in kept and not os.path.exists(p) and not os.path.exists(p + ".tmp")


def test_a_range_without_any_hdr_nal_keeps_no_file(tmp_path):
    data, starts = make_mkv([30_000] * 14, video=lambda i, n: [(1, 0, sx.length_prefixed([SLICE], 4))], subs=False)
    p, kept = hdr_keep(tmp_path, data, starts[2], starts[10])
    assert kept == {"records": 0, "bytes": 0} and not os.path.exists(p) and not os.path.exists(p + ".tmp")


def test_a_damaged_block_is_an_error_of_the_tap_alone(tmp_path):
    data, starts = make_mkv([30_000] * 14, subs=False)  # video bytes that are no NAL stream
    p, kept = hdr_keep(tmp_path, data, starts[2], starts[10])
    assert "NAL runs past" in kept["error"] and not os.path.exists(p + ".tmp")


# ---- MP4

def mp4_stream(n=40):
    """(bytes, samples [(offset, size, display ticks)]): video samples with audio-like bytes between them"""
    out, samples = bytearray(), []
    for i in range(n):
        out += b"\xee" * (13 + i % 5)
        o = (i * 7) % n  # display order differs from decode order
        nals = [HP(i // 6), SLICE] + ([RPU(i // 3)] if i % 4 else [])
        if i % 11 == 5:
            nals = [SLICE]
        s = sx.length_prefixed(nals, 4)
        samples.append((len(out), len(s), o * 1000))
        out += s
    return bytes(out), samples


@pytest.mark.parametrize("step", [1, 7, 4096])
def test_an_mp4_tap_takes_the_nals_out_of_the_samples_as_their_bytes_stream_by(tmp_path, step):
    data, samples = mp4_stream()
    p = str(tmp_path / ".hdrm-x")
    lo, hi = samples[3][0], samples[30][0]
    tap = subkeep.Mp4HdrTap(lo, hi, 1, 4, [s for s in samples if lo <= s[0] < hi], p)
    try:
        feed(tap, data, step)
        kept = tap.commit(SHA)
    finally:
        tap.close()
    assert "error" not in kept
    hdrm = subkeep.load(p, samples[10][0], samples[25][0], SHA)
    sel = [(k, s) for k, s in enumerate(samples) if samples[10][0] <= s[0] < samples[25][0]]
    got = sx.kept_meta(hdrm, 1, {k: s[2] for k, s in sel})
    for k, s in sel:
        want = [x for x in sx.split_nals(data[s[0]:s[0] + s[1]], 4) if sx._is_rpu(x) or sx._is_hdr10plus_sei(x)]
        if want:
            assert got[k] == [bytes(x) for x in want]
    assert all(k in got for k, _s in sel)  # a sample with none of its own takes the nearest record
    assert any(x for x in got.values())
    with pytest.raises(ValueError):
        subkeep.load(p, samples[1][0], samples[25][0], SHA)  # the kept range starts later


def test_an_mp4_read_that_skips_bytes_keeps_nothing(tmp_path):
    data, samples = mp4_stream()
    p = str(tmp_path / ".hdrm-x")
    tap = subkeep.Mp4HdrTap(samples[3][0], samples[30][0], 1, 4, samples[3:30], p)
    try:
        feed(tap, data, 100, skip=samples[3][0] + 2)
        kept = tap.commit(SHA)
    finally:
        tap.close()
    assert "error" in kept and not os.path.exists(p) and not os.path.exists(p + ".tmp")


# ---- the rebuild side

def test_each_rebuilt_picture_takes_the_originals_nals_ahead_of_the_donors_and_meta_drops_the_kind():
    vt, v, want = _stretch()
    kept = {k: [_HPk(k), _RPUk(k)] for k in want if k % 3}  # pictures 3, 6, 9 are not in the dict: donor_meta itself adds none
    meta, per = sx.donor_meta(vt, v, _dv(8), _donor(), want, [_HPk(99), _RPUk(99)], True, kept=kept)
    assert meta == []
    assert per == {k: kept.get(k, []) for k in want}


def _fake_hdrm(times):
    return (None, [(0, 1, t, 0, sx.length_prefixed([_RPUk(t)], 4)) for t in times])


def test_kept_meta_gives_every_key_the_nearest_record_even_past_the_last_or_off_by_more_than_half_a_frame():
    hdrm = _fake_hdrm([0, 40, 80, 120])
    got = sx.kept_meta(hdrm, 1, {"a": 80, "rasl": 160, "late": 65, "far": 1000})
    assert got == {"a": [_RPUk(80)], "rasl": [_RPUk(120)], "late": [_RPUk(80)], "far": [_RPUk(120)]}  # 65 is 0.6 frame off 40
    assert sx.kept_meta(hdrm, 1, {"x": 500}) == {"x": [_RPUk(120)]}  # one key: no tolerance either
    assert sx.kept_meta(hdrm, 4, {"a": 0}) == {} and sx.kept_meta(None, 1, {"a": 0}) == {}


def test_donor_meta_gives_an_unmatched_picture_the_kept_rpu_not_none():
    vt, v, want = _stretch()
    kept = sx.kept_meta(_fake_hdrm([0]), 1, {k: 100 + k for k in want})  # every picture is far from the one record
    meta, per = sx.donor_meta(vt, v, _dv(8), _donor(), want, [_RPUk(99)], False, kept=kept)
    assert meta == [] and per == {k: [_RPUk(0)] for k in want}


def test_a_kind_the_keep_lacks_still_comes_from_the_donor_and_then_the_repeat():
    vt, v, want = _stretch()
    kept = {k: [_RPUk(k)] for k in want}
    meta, per = sx.donor_meta(vt, v, _dv(8), _donor(), want, [_HPk(99), _RPUk(99)], True, kept=kept)
    assert meta == [] and per == {k: [_RPUk(k), _HPk_donor(k)] for k in want}
    meta, per = sx.donor_meta(vt, v, _dv(8), None, want, [_HPk(99), _RPUk(99)], True, kept=kept)
    assert meta == [_HPk(99)] and per == {k: [_RPUk(k)] for k in want}  # no donor: the original's last SEI repeats


def test_without_a_keep_the_donor_path_is_as_before():
    vt, v, want = _stretch()
    assert sx.donor_meta(vt, v, _dv(8), _donor(), want, [_HPk(99), _RPUk(99)], True, kept={}) == \
        sx.donor_meta(vt, v, _dv(8), _donor(), want, [_HPk(99), _RPUk(99)], True)


def test_kept_rpus_lose_their_el_mapping_when_the_track_has_an_el():
    vt, v, want = _stretch(vt_dv=(7, 6))
    kept = {k: [MEL] for k in want}
    meta, per = sx.donor_meta(vt, v, _dv(8), None, want, [], False, kept=kept, drop_el=True)
    assert per == {k: [dvrpu.drop_el(MEL)] for k in want}
    assert all("nlq" not in dvrpu.parse_rpu(x[0]) for x in per.values())


@pytest.mark.parametrize("cut", [False, True])
def test_a_kept_rpu_that_cannot_lose_its_el_leaves_the_kept_rpus_out_and_the_repeat_decides(monkeypatch, caplog, cut):
    vt, v, want = _stretch(vt_dv=(7, 6))
    bad = _RPUk(3)
    kept = {k: [_HPk(k), bad if k == 3 else MEL] for k in want}
    real = dvrpu.drop_el

    def drop(n):
        if n == bad and cut:
            raise ValueError("RPU ends early")
        return None if n == bad else real(n)
    monkeypatch.setattr(dvrpu, "drop_el", drop)
    with caplog.at_level(logging.WARNING):
        meta, per = sx.donor_meta(vt, v, _dv(8), None, want, [MEL], False, kept=kept, drop_el=True)
    assert meta == [MEL] and per == {k: [_HPk(k)] for k in want}  # the SEI still apply, the RPU is the original's repeat
    assert "left out" in caplog.text


def _HPk(i):  # noqa: N802
    return bytes([39 << 1, 1, 4, 0x20, 0xB5, 0x00, 0x3C, 0x00, 0x01, 100 + i])


def _HPk_donor(i):  # noqa: N802  # the donor's picture i: test_stitch._HP
    return bytes([39 << 1, 1, 4, 0x20, 0xB5, 0x00, 0x3C, 0x00, 0x01, i])


def _RPUk(i):  # noqa: N802
    return bytes([62 << 1, 1, 0x19, 50 + i])


def test_the_mp4_rebuild_takes_the_kept_nals_by_sample_ahead_of_the_donor(monkeypatch):
    monkeypatch.setattr(sx, "MkvLayout", lambda p: SimpleNamespace(**vars(_donor()), f=SimpleNamespace(close=lambda: None)))
    last = (1, 0, True, sx.length_prefixed([bytes([1 << 1, 1, 0]), _RPUk(99)], 4), 0)
    orig = SimpleNamespace(cts=[i * 1000 for i in range(10)], timescale=25000, vtrack=1, vcues=lambda: [(0, 0)], end=10 ** 9,
                           clusters=lambda a, b, strict=False: [(0, 0, 0, [last])])
    vt = dict(codec=mp4stitch.HEVC, dv=(8, 1), w=3840, h=2160)
    v = dict(pix_fmt="yuv420p10le", hdr=dict(hdr10plus=False))
    rv = _dv(8)
    recs = [(0, 1, i * 1000, None, len(_RPUk(i)).to_bytes(4, "big") + _RPUk(i)) for i in range(2, 8) if i != 4]
    hdrm = ({1: 4}, recs)
    meta, per = mp4stitch._donor_meta(orig, vt, v, rv, "r.mkv", 2, 8, 0.0, 0.0, 100, hdrm=hdrm)
    assert per[2] == [_RPUk(2)] and per[4] == [_RPUk(3)] and per[7] == [_RPUk(7)]  # not the donor's _RPU(i); 4 carried none: nearest
    assert meta == []


# ---- the offload

def _setup(tmp_path, data):
    e = Env(tmp_path, size=MIB)
    with open(e.lib, "wb") as f:
        f.write(data)
    os.utime(e.lib, ns=(MTIME_NS, MTIME_NS))
    e.data, e.sha = data, hashlib.sha256(data).hexdigest()
    e.row["sha256"] = e.sha
    st.upsert(e.db, e.row)
    return e


def _probe_unknown(monkeypatch):
    monkeypatch.setattr(sx, "ffprobe_json", lambda *a, **k: (_ for _ in ()).throw(OSError("no ffprobe")))  # cannot tell: tap it


def _no_tmp(e):
    return not [n for n in os.listdir(os.path.dirname(e.stub)) if n.endswith(".tmp")]


@needs_punch
def test_an_mkv_offload_keeps_the_hdr_nals_of_the_punched_range_and_remove_deletes_them(tmp_path, monkeypatch):
    _probe_unknown(monkeypatch)
    data, starts = make_mkv([1_000_000] * 70, video=video, vtracks=(4,), subs=False)
    e = _setup(tmp_path, data)
    try:
        r = e.offload()
        assert r.ok, r
        row = st.get(e.db, e.row["id"])
        side = subkeep.hdrm_path(e.stub, e.row["id"])
        hdrm = subkeep.load(side, row["punch_lo"], row["punch_hi"], e.sha)
        i0, i1 = starts.index(row["punch_lo"]), starts.index(row["punch_hi"])
        ticks = {t: t for i in range(i0, i1) for t in (i * 2000 + o * 40 for o in range(PER))}
        got, want = sx.kept_meta(hdrm, 1, ticks), truth(starts, i0, i1, 1)
        assert got.keys() == ticks.keys() and {k: got[k] for k in want} == want
        ev = [x for x in st.events(e.db, e.row["id"]) if x["kind"] == "offload_start"][-1]["detail"]
        assert ev["hdr_kept"]["records"] == len(hdrm[1]) and ev["hdr_kept"]["bytes"] == os.path.getsize(side)
        assert ev["subs_kept"]["freed"] == row["punch_hi"] - row["punch_lo"] - os.path.getsize(subkeep.ahash_path(e.stub, e.row["id"])) - os.path.getsize(side)
        assert _no_tmp(e)
        subkeep.remove(e.stub, e.row["id"])
        assert not os.path.exists(side) and not os.path.exists(side + ".tmp")
    finally:
        e.db.close()


@needs_punch
@pytest.mark.parametrize("how", ["open", "feed", "commit"])
def test_an_hdr_tap_failure_never_stops_an_mkv_offload(tmp_path, monkeypatch, caplog, how):
    _probe_unknown(monkeypatch)
    if how == "open":
        monkeypatch.setattr(subkeep, "HdrTap", lambda *a, **k: (_ for _ in ()).throw(OSError("no room")))
    elif how == "feed":
        monkeypatch.setattr(subkeep.HdrTap, "_picture", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    else:
        monkeypatch.setattr(subkeep.HdrTap, "commit", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    data, _starts = make_mkv([1_000_000] * 70, video=video, vtracks=(4,), subs=False)
    e = _setup(tmp_path, data)
    try:
        with caplog.at_level(logging.WARNING):
            r = e.offload()
        assert r.ok, r
        assert "HDR metadata of the punched range not kept" in caplog.text
        assert not os.path.exists(subkeep.hdrm_path(e.stub, e.row["id"])) and _no_tmp(e)
        assert os.path.exists(subkeep.ahash_path(e.stub, e.row["id"]))  # the other kept files are unaffected
    finally:
        e.db.close()


@needs_punch
def test_an_sdr_file_is_not_tapped(tmp_path, monkeypatch):
    monkeypatch.setattr(sx, "ffprobe_json", lambda *a, **k: {"streams": [{"codec_type": "video", "color_transfer": "bt709"}]})
    data, _starts = make_mkv([1_000_000] * 70, video=video, vtracks=(4,), subs=False)
    e = _setup(tmp_path, data)
    try:
        assert e.offload().ok
        assert not os.path.exists(subkeep.hdrm_path(e.stub, e.row["id"]))
    finally:
        e.db.close()


RPU_MP4 = lambda i: bytes([62 << 1, 1, 0x19, i % 250, 3, 3])  # noqa: E731


def _mp4_hdr_plan(rpu_in_video=True):
    def plan(path, cut, mp4, mkv_tracks):
        m = mp4stitch.Mp4Layout(path)
        try:
            i, j = (m.offs.index(min(o for o in m.offs if o >= cut[0])), len([o for o in m.offs if o < cut[1]]))
            return m.vtrack, 4, [(m.offs[k], m.sizes[k], m.cts[k]) for k in range(i, j)]
        finally:
            m.f.close()
    return plan


@needs_punch
def test_an_mp4_offload_keeps_the_hdr_nals_and_a_failure_of_the_tap_does_not_abort_it(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(ops, "_hdr_plan", _mp4_hdr_plan())
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    e = Env(tmp_path / "a", size=1 << 20)
    data = make_mp4(e.lib, 1, rpu=RPU_MP4)
    os.utime(e.lib, ns=(MTIME_NS, MTIME_NS))
    e.data, e.sha = data, hashlib.sha256(data).hexdigest()
    e.row["sha256"] = e.sha
    st.upsert(e.db, e.row)
    try:
        assert e.offload().ok
        row = st.get(e.db, e.row["id"])
        hdrm = subkeep.load(subkeep.hdrm_path(e.stub, e.row["id"]), row["punch_lo"], row["punch_hi"], e.sha)
        assert len(hdrm[1]) > 10
        assert all(sx._is_rpu(r[4][4:]) for r in hdrm[1])
    finally:
        e.db.close()
    monkeypatch.setattr(subkeep.Mp4HdrTap, "_picture", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    e = Env(tmp_path / "b", size=1 << 20)
    data = make_mp4(e.lib, 1, rpu=RPU_MP4)
    os.utime(e.lib, ns=(MTIME_NS, MTIME_NS))
    e.data, e.sha = data, hashlib.sha256(data).hexdigest()
    e.row["sha256"] = e.sha
    st.upsert(e.db, e.row)
    try:
        with caplog.at_level(logging.WARNING):
            r = e.offload()
        assert r.ok, r  # an MP4's own kept-bytes error aborts; the HDR tap's never
        assert "HDR metadata of the punched range not kept" in caplog.text
        assert not os.path.exists(subkeep.hdrm_path(e.stub, e.row["id"])) and _no_tmp(e)
        assert os.path.exists(subkeep.path_for(e.stub, e.row["id"]))
    finally:
        e.db.close()
