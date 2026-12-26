"""How plan() uses the TrueHD helpers (thd_open, thd_fit, thd_finish, thd_make): in what order, with which arguments and byte
budget, the refusals, a donor whose sound ends early or has another rate. Real plan() of a made-up AV1 original (the recorded
encodes of test_av1stitch) with a TrueHD track muxed in; sound is synthetic noise; the plan stops before any video is encoded."""
import json

import pytest

from tiering.offload import stitch as st
from tiering.offload.tests.test_av1stitch import DONORS, FPS, LEN, SRC, T0, _ff, av1_ffmpeg  # noqa: F401
from tiering.offload.tests.test_truehd_encode import major, pk_of, synthetic  # noqa: F401

NOISE = SRC[4:]  # the sound both releases share, which lines the donor up
FIVE_ONE = "volume=%s,pan=5.1|FL=c0|FR=c0|FC=c0|LFE=c0|BL=c0|BR=c0"


class Planned(BaseException):
    pass


def files(tmp_path, monkeypatch, thd, donor_audio=("-ac", "2", "-c:a", "ac3"), cut=(), ac3=False):
    """(original with a TrueHD track, and the AC3 track of the recorded encode that lines the donor up if ac3, donor): thd is the TrueHD sound's -af, or the units of a 7.1 track"""
    monkeypatch.setattr(st, "av1_seq_edits", lambda *a: {})
    monkeypatch.setattr(st, "_AV1_FIT", {})
    p = lambda n: str(tmp_path / n)  # noqa: E731
    _ff(*SRC, "-pix_fmt", "yuv420p10le", "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
        "-c:v", "librav1e", "-speed", "10", "-qp", "100", "-g", str(FPS), "-c:a", "ac3", p("rav1e.mkv"))
    _ff(*SRC, *DONORS["sdr"], "-c:a", "ac3", p("d0.mkv"))
    if isinstance(thd, list):  # the units of a 7.1 track
        open(p("o.thd"), "wb").write(b"".join(thd))
        _ff("-f", "truehd", "-i", p("o.thd"), "-c", "copy", p("t.mka"))
    else:
        _ff(*NOISE, "-af", thd + ",aformat=sample_fmts=s32", "-c:a", "truehd", "-strict", "-2", p("t.mka"))
    _ff("-i", p("rav1e.mkv"), "-i", p("t.mka"), "-map", "0" if ac3 else "0:v", "-map", "1:a", "-c", "copy", p("orig.mkv"))
    _ff("-i", p("d0.mkv"), *cut, *NOISE, "-map", "0:v", "-map", "1:a", "-c:v", "copy", *donor_audio, p("donor.mkv"))
    assert st.rebuild_blockers(p("orig.mkv")) is None
    return p("orig.mkv"), p("donor.mkv")


def plan(tmp_path, monkeypatch, orig, donor):
    """(plan's namespace or None, what the TrueHD helpers were called with in order, the report): the helpers run as they are"""
    log, box = [], []
    real = st.plan

    def stop(a, rep, work):
        box.append(real(a, rep, work))
        raise Planned
    monkeypatch.setattr(st, "plan", stop)

    def spy(name, show):
        f = getattr(st, name)

        def w(*a, **k):
            log.append(e := [name])  # in the order of the calls: thd_open's probe finishes inside it
            r = f(*a, **k)
            e.extend(show(a, r))
            return r
        monkeypatch.setattr(st, name, w)
    spy("thd_open", lambda a, r: (a[0]["ch"], a[2]))  # track's channels, the run's state g
    spy("thd_fit", lambda a, r: (a[1], r))  # budget, (units, bits)
    spy("thd_finish", lambda a, r: (a[3], a[4], a[1]["bits"], sum(map(len, r))))  # first unit, count, bits, bytes
    try:
        st.main(["--orig", orig, "--repl", donor, "--t0", str(T0), "--len", str(LEN), "--out", str(tmp_path / "out"), "--video-encoder", "libaom-av1"])
    except Planned:
        return box[0], log, None
    return None, log, json.load(open(str(tmp_path / "out" / "report.json")))


def units(S, n):
    return [x[2] for x in sorted((x for iv in S.aux_by for x in iv if x[0] == n), key=lambda x: x[1])]


def check_run(S, log, ch):
    """the order plan calls the helpers in and what it gives them; returns (track, units, g)"""
    n = next(t["number"] for t in S.otr if t["codec"] == "A_TRUEHD")
    names = [x[0] for x in log]
    assert names[:3] == ["thd_open", "thd_finish", "thd_fit"] and names.count("thd_open") == names.count("thd_fit") == 1
    assert set(names[3:]) == {"thd_finish"}  # the probe of the first join's check byte is made inside thd_open
    _, och, g = log[0]
    assert och == ch and log[1][1:4] == [0, st.THD_FIRST_UNITS, st.THD_BITS[0]]
    _, budget, (us, bits) = log[2]
    finishes = log[3:]
    N = finishes[0][2]
    assert [x[1] for x in finishes] == [0] * len(finishes) and {x[2] for x in finishes} == {N} and finishes[-1][3] == bits  # one run from unit 0
    assert [x[3] for x in finishes] == list(st.THD_BITS[:len(finishes)])
    got = units(S, n)
    assert got == us and len(got) == N and major(got[0]) and st.thd_check(got[0]) == g["lc"]  # the first join carries thd_open's check bytes
    assert major(got[16]) and st.thd_check(got[16]) != g["lc"]
    assert budget == pytest.approx(S.stats[n][0] / max(S.gap_s * 1200, 1) * N) and sum(map(len, got)) <= budget  # the bytes the original's units took
    return n, got, g


def test_a_5_1_track_is_opened_then_fitted_and_finished_from_unit_0_in_the_room_of_the_original_s_bytes(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    orig, donor = files(tmp_path, monkeypatch, FIVE_ONE % 1)
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is not None, rep
    n, got, g = check_run(S, log, 6)
    assert major(g["sync"]) and len(g["lc"]) == got[0][20] >> 4 and log[2][2][1] == st.THD_BITS[0]


def test_an_original_of_few_bytes_gets_fewer_significant_bits_and_the_note_says_so(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    orig, donor = files(tmp_path, monkeypatch, "volume=0.003,pan=5.1|FL=c0|FR=c0|FC=c0")
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is not None, rep
    n, got, _g = check_run(S, log, 6)
    bits = log[2][2][1]
    assert bits < st.THD_BITS[0] and len(log[3:]) > 1
    assert log[-2][4] > log[2][1] >= log[-1][4]  # one try too big for the room, the last fits
    assert any("%d of 24 significant bits" % bits in x for x in S.strat[n]["notes"])


def seven_one(syn, secs):
    """a plain 7.1 original of secs seconds: the stored merged units over and over, each with the timing that continues the one before"""
    e5, e4, _ref = syn
    grp = st.thd_units(pk_of(e5, 1) + pk_of(e4, 2), 18, 8, e5[0][:11] + b"\x4f" + e5[0][12:])[:16]
    return [st.truehd_retime(grp[i % 16], i * 40 & 0xFFFF) for i in range(secs * 1200)]


def test_a_7_1_track_takes_the_originals_plain_7_1_sync_and_merges_two_encodes(av1_ffmpeg, synthetic, tmp_path, monkeypatch):  # noqa: F811
    orig, donor = files(tmp_path, monkeypatch, seven_one(synthetic, 18), ac3=True)
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)
    _, och, g = log[0]
    assert och == 8 and major(g["sync"]) and int.from_bytes(g["sync"][10:12], "big") & 0x1FFF == st.THD_71  # opened with the original's own sync
    if S is None and "one substream" in str(rep):
        pytest.skip("this ffmpeg writes 5.1 TrueHD as one substream")
    assert S is not None, rep
    n, got, g = check_run(S, log, 8)
    assert len(g["lc"]) == 3
    assert all(x[20] >> 4 == 3 and x[10:12] == g["sync"][10:12] for x in got if major(x))  # the original's sync announces ours, three substreams


def not_plain(u):
    """a major sync unit announcing 8 channels as 5.1 and two height ones (bits 0-4), with the checksum of its sync"""
    u = bytearray(u)
    u[10:12] = (int.from_bytes(u[10:12], "big") & 0xE000 | 0x1F).to_bytes(2, "big")
    u[30:32] = st.thd8_sync_crc(bytes(u[4:30]))
    return bytes(u)


def test_an_8_channel_original_that_is_not_plain_7_1_is_refused_before_anything_is_encoded(av1_ffmpeg, synthetic, tmp_path, monkeypatch):  # noqa: F811
    o8 = [not_plain(u) if major(u) else u for u in seven_one(synthetic, 18)]
    orig, donor = files(tmp_path, monkeypatch, o8, ac3=True)
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is None and "cannot be encoded: the original's 8-channel major sync assigns channels" in rep["result"], rep
    assert [x[0] for x in log] == ["thd_open"]  # no encode of the donor: not the probe, not a fit


def test_a_donor_whose_sound_ends_before_the_gap_does_is_refused_not_played_silent(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    orig, donor = files(tmp_path, monkeypatch, FIVE_ONE % 1, cut=("-t", "14.5"))
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is None and "(A_TRUEHD) cannot be encoded: the encoder's packets are not whole TrueHD units from a major sync (" in rep["result"], rep


def test_a_donor_of_another_rate_is_made_into_units_of_the_originals(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    orig, donor = files(tmp_path, monkeypatch, FIVE_ONE % 1, donor_audio=("-ac", "2", "-ar", "44100", "-c:a", "ac3"))
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is not None, rep
    n, got, g = check_run(S, log, 6)
    assert all(x[8] >> 4 == 0 for x in got if major(x))  # 48000 Hz, the sampling rate code of the original's
