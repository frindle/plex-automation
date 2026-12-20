"""The fast Cues parser (cue_refs / cue_tuples) matches the original one, damaged tails included."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from tiering.offload import stitch as st  # noqa: E402


def _ref_cue_point_refs(buf, base, ps, pe):  # the original parser, kept as the reference
    u = st._u
    t, t_at, t_len, tps = 0, None, 0, []
    for e, a, b in st.children(buf, ps, pe):
        if e == st.CUETIME:
            t, t_at, t_len = u(buf[a:b]), base + a, b - a
        elif e == st.CUETRACKPOS:
            r = dict(track=0, pos=None, pos_at=None, pos_len=0, rel=None, rel_at=None, rel_len=0, block_num=False)
            for e2, a2, b2 in st.children(buf, a, b):
                if e2 == st.CUETRACK:
                    r["track"] = u(buf[a2:b2])
                elif e2 == st.CUECLUSTERPOS:
                    r.update(pos=u(buf[a2:b2]), pos_at=base + a2, pos_len=b2 - a2)
                elif e2 == st.CUERELPOS:
                    r.update(rel=u(buf[a2:b2]), rel_at=base + a2, rel_len=b2 - a2)
                elif e2 == st.CUEBLOCKNUM:
                    r["block_num"] = True
            if r["pos"] is not None:
                tps.append(r)
    for r in tps:
        r.update(t=t, t_at=t_at, t_len=t_len)
    return tps


def _ref_cue_refs(buf, base=0, lenient=False):
    out = []
    try:
        for eid, ps, pe in st.children(buf):
            if eid == st.CUEPOINT:
                try:
                    out += _ref_cue_point_refs(buf, base, ps, pe)
                except (ValueError, IndexError):
                    if not lenient:
                        raise
    except (ValueError, IndexError):
        if not lenient:
            raise
    return out


def el(eid, payload):
    return st.enc_id(eid) + st.enc_size(len(payload)) + payload


def num(v, n=None):
    return v.to_bytes(n or max(1, (v.bit_length() + 7) // 8), "big")


def ctp(track, pos, rel=None, block=None, pos_len=None):
    p = el(st.CUETRACK, num(track)) + el(st.CUECLUSTERPOS, num(pos, pos_len))
    if rel is not None:
        p += el(st.CUERELPOS, num(rel))
    if block is not None:
        p += el(st.CUEBLOCKNUM, num(block))
    return el(st.CUETRACKPOS, p)


def point(t, *tps):
    return el(st.CUEPOINT, el(st.CUETIME, num(t)) + b"".join(tps))


def good_cues():
    return b"".join([
        el(0xEC, b"\0\0"),  # a Void between points
        point(0, ctp(1, 100, rel=5, block=2), ctp(2, 100)),
        point(300, ctp(1, 70000, pos_len=4)),
        point(200, ctp(2, 5), ctp(1, 70000)),  # out of time order
        point(900, el(st.CUETRACKPOS, el(st.CUETRACK, num(1)))),  # no ClusterPosition: dropped
        point(1000, ctp(1, 2 ** 40)),
    ])


def test_same_as_reference():
    buf = good_cues()
    got = st.cue_refs(buf, 77)
    assert got == _ref_cue_refs(buf, 77) and len(got) == 6
    assert st.cue_tuples(buf) == [(r["t"], r["track"], r["pos"]) for r in got]


@pytest.mark.parametrize("cut", [-1, -3, -9])
def test_damaged_tail_lenient(cut):
    buf = good_cues()[:cut]
    with pytest.raises((ValueError, IndexError)):
        st.cue_refs(buf)
    with pytest.raises((ValueError, IndexError)):
        st.cue_tuples(buf)
    refs = _ref_cue_refs(buf, 5, lenient=True)
    assert st.cue_refs(buf, 5, lenient=True) == refs and 0 < len(refs) < 6
    assert st.cue_tuples(buf, lenient=True) == [(r["t"], r["track"], r["pos"]) for r in refs]


def test_bad_point_in_the_middle_is_skipped_when_lenient():
    bad = el(st.CUEPOINT, el(st.CUETIME, num(5)) + b"\xb7\x85\x01")  # a CueTrackPositions that overruns
    buf = point(0, ctp(1, 1)) + bad + point(9, ctp(1, 2))
    assert st.cue_tuples(buf, lenient=True) == [(0, 1, 1), (9, 1, 2)]
    assert st.cue_refs(buf, lenient=True) == _ref_cue_refs(buf, lenient=True)
    with pytest.raises((ValueError, IndexError)):
        st.cue_tuples(buf)
