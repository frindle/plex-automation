"""stitch.py's VP9 path on byte-level frames: superframes, the key frame header, the colour patch and the checks on our blocks."""
import pytest

from tiering.offload import stitch as st


def _bits(fields):
    s = "".join(format(v, "0%db" % n) for v, n in fields)
    return int(s + "0" * (-len(s) % 8), 2).to_bytes((len(s) + 7) // 8, "big")


def _key(profile=0, depth=10, cs=2, rng=0, w=1920, h=1080, show=1, ss=(1, 1), render=None):
    f = [(2, 2), (profile & 1, 1), (profile >> 1, 1)] + [(0, 1)] * (profile == 3) + [(0, 1), (0, 1), (show, 1), (0, 1),
                                                                                  (0x498342, 24)]
    f += [(depth == 12, 1)] * (profile >= 2) + [(cs, 3)]
    f += [(1, 1)] * 0 if cs == 7 else [(rng, 1)]
    if profile & 1:
        f += [(0, 1)] if cs == 7 else [(ss[0], 1), (ss[1], 1)]
        f += [(0, 1)]
    f += [(w - 1, 16), (h - 1, 16), (render is not None, 1)] + ([(render[0] - 1, 16), (render[1] - 1, 16)] if render else [])
    return _bits(f) + bytes(20)


INTER = _bits([(2, 2), (0, 1), (0, 1), (0, 1), (1, 1), (1, 1), (0, 1)]) + bytes(9)  # show_existing 0, non-key, shown
HIDDEN = _bits([(2, 2), (0, 1), (0, 1), (0, 1), (1, 1), (0, 1), (0, 1), (0, 1)]) + bytes(9)  # non-key, hidden
SHOW_EXISTING = _bits([(2, 2), (0, 1), (0, 1), (1, 1), (3, 3)])


def _super(*frames, mag=2):
    idx = bytes([0xC0 | (mag - 1) << 3 | len(frames) - 1])
    return b"".join(frames) + idx + b"".join(len(f).to_bytes(mag, "little") for f in frames) + idx


OF = st.vp9_header(_key(cs=2, rng=0))


def test_frames_split_a_superframe_and_leave_a_plain_block():
    assert st.vp9_frames(INTER) == [(0, INTER)]
    assert st.vp9_frames(_super(HIDDEN, INTER)) == [(0, HIDDEN), (len(HIDDEN), INTER)]
    bad = bytearray(_super(HIDDEN, INTER))
    bad[-2] ^= 1
    with pytest.raises(ValueError):
        st.vp9_frames(bytes(bad))


def test_header_reads_a_key_frame():
    h = st.vp9_header(_key(profile=2, depth=10, cs=2, rng=1, w=3840, h=2160, render=(3840, 2160)))
    assert (h["profile"], h["bit_depth"], h["color_space"], h["color_range"], h["w"], h["h"], h["ss"]) == (
        2, 10, 2, 1, 3840, 2160, (1, 1))
    assert st.vp9_header(_key(profile=0))["bit_depth"] == 8
    assert st.vp9_header(_key(profile=1, ss=(0, 0)))["ss"] == (0, 0)
    assert st.vp9_header(INTER)["key"] is False and st.vp9_header(HIDDEN)["show"] is False
    assert st.vp9_header(SHOW_EXISTING)["show"] is True
    with pytest.raises(ValueError):
        st.vp9_header(b"\x00" * 8)


def test_key_why():
    assert st.vp9_key_why(_key()) is None
    assert st.vp9_key_why(_super(HIDDEN, INTER)) == "not a key frame"
    assert "hidden key" in st.vp9_key_why(_key(show=0))
    assert st.vp9_key_why(b"") == "unreadable"


def test_check_sets_colour_to_the_originals_without_changing_length():
    mine = _key(cs=1, rng=1)
    out, why = st.vp9_check(OF, mine, True)
    assert why == [] and len(out) == len(mine)
    h = st.vp9_header(out)
    assert (h["color_space"], h["color_range"]) == (2, 0)
    assert st.vp9_header(out)["w"] == 1920


def test_check_names_what_differs():
    assert st.vp9_check(OF, _key(w=1280, h=720), True)[1] == ["w", "h", "render"]
    assert st.vp9_check(OF, _key(profile=2), True)[1] == ["profile", "bit_depth"]
    assert st.vp9_check(OF, _key(cs=7), True)[1] == ["ss", "RGB"]
    assert st.vp9_check(OF, INTER, True)[1] == ["a key frame flag that does not match the frame"]
    assert st.vp9_check(OF, _super(HIDDEN, INTER), False)[1] == []
    assert st.vp9_check(OF, HIDDEN, False)[1] == ["0 pictures shown by one block"]
    assert st.vp9_check(OF, _super(INTER, INTER), False)[1] == ["2 pictures shown by one block"]
    assert st.vp9_check(OF, b"\x00", False)[1]


def test_junction_needs_a_shown_key_frame_at_b():
    assert st.junction_at_b("V_VP9", 0, [(0, _key())])[3] is None
    assert "not a key frame" in st.junction_at_b("V_VP9", 0, [(0, INTER)])[3]


def test_blocker_why_refuses_what_the_encoder_cannot_write():
    vt = {"w": 1920, "h": 1080}
    assert st.vp9_blocker_why(OF, vt) is None
    assert "profile 1" in st.vp9_blocker_why(st.vp9_header(_key(profile=1, ss=(0, 0))), vt)
    assert "profile 3" in st.vp9_blocker_why(st.vp9_header(_key(profile=3)), vt)
    assert "not the track's" in st.vp9_blocker_why(OF, {"w": 1280, "h": 720})


def test_vp9_refuses_while_the_gpu_lab_has_not_proved_it(monkeypatch):
    monkeypatch.setattr(st, "VP9_PROVEN", False)
    assert "not proved" in st.vp9_blockers(None, {"number": 1})


def test_vp9_qsv_encodes_each_interval_on_its_own_because_it_ignores_forced_key_frames(tmp_path, monkeypatch):
    # lab 2785: vp9_qsv wrote one key frame for a 180 s encode with -force_key_frames at every cue; -g did work.
    # An interval's encode starts with a key frame, so each cue interval is its own encode (no key list)
    from fractions import Fraction
    from types import SimpleNamespace
    asked = []
    monkeypatch.setattr(st, "video_cmd", lambda v, src, ss, dur, bps, mx, bs, keys, out, frames=None: asked.append((round(ss * 25), keys, frames)) or ("enc",))
    monkeypatch.setattr(st, "vpackets", lambda S, path, slots: [(t, i == 0, bytes(800)) for i, t in enumerate(slots)])
    ivs = [{"t": i * 1000, "pos": 5000 + i * 60_000, "end_pos": 65_000 + i * 60_000, "end_t": (i + 1) * 1000} for i in range(3)]
    S = SimpleNamespace(
        chunks=[dict(i0=0, i1=3, k0=0, k1=75, bps=400_000, maxr=450_000)], vtn=1, copy_video=False, ivs=ivs, kidx=[0, 25, 50], N=75,
        fps=Fraction(25), target=[k * 40 for k in range(75)], aux_by=[[], [], []], placed_v=[], v={"enc": "vp9_qsv"}, repl="r",
        tmp=lambda name: str(tmp_path / name), timed=lambda cmd: None, v_start=lambda k: k / 25, ps_est=0, fb=0, pid=None,
        secs=lambda t: t / 1000)
    p0, blob, per = st.build_chunk(S, 0)
    assert p0 == 5000 and len(blob) == 180_000
    assert asked[:3] == [(0, [], 25), (25, [], 25), (50, [], 25)]
