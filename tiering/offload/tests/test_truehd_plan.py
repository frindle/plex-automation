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


def files(tmp_path, monkeypatch, thd, donor_audio=("-ac", "2", "-c:a", "ac3"), cut=(), ac3=False, delay=0, gate=None, skew=0, enc="truehd"):
    """(original with a TrueHD track, and the AC3 track of the recorded encode that lines the donor up if ac3, donor): thd is the TrueHD sound's -af,
    or the units of a 7.1 track; the donor's sound is delay seconds late, the original's skew seconds after its video's clusters; the offload gate says gate (None: the original may be offloaded)"""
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
        _ff(*NOISE, "-af", thd + ",aformat=sample_fmts=s32", "-c:a", enc, "-strict", "-2", p("t.mka"))
    _ff("-i", p("rav1e.mkv"), "-itsoffset", str(skew), "-i", p("t.mka"), "-map", "0" if ac3 else "0:v", "-map", "1:a", "-c", "copy", p("orig.mkv"))
    _ff("-i", p("d0.mkv"), *cut, *NOISE, "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-af", "adelay=%d:all=1" % (delay * 1000), *donor_audio, p("donor.mkv"))
    why = st.rebuild_blockers(p("orig.mkv"))
    assert (why is None) if gate is None else gate in why, why
    return p("orig.mkv"), p("donor.mkv")


def plan(tmp_path, monkeypatch, orig, donor, cmds=None):
    """(plan's namespace or None, what the TrueHD helpers were called with in order, the report): the helpers run as they are;
    the ffmpeg commands that write TrueHD are added to cmds"""
    log, box = [], []
    real, run = st.plan, st.audio_run

    def spy_run(cmd, *a, **k):
        if cmds is not None and ("-c:a", "truehd") in zip(cmd, cmd[1:]):
            cmds.append(cmd)
        return run(cmd, *a, **k)
    monkeypatch.setattr(st, "audio_run", spy_run)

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


def aux_of(S, n):
    """[(tick, unit)] of track n's units the plan stored for the gap, in time order"""
    return sorted(((x[1], x[2]) for iv in S.aux_by for x in iv if x[0] == n), key=lambda x: x[0])  # stable: units share a tick


def original_units(S, n):
    """(the original's own units of track n [(seconds, data)], the index of the first one lost, the index of the first one of B's cluster,
    the index of the major sync after the gap): what the run has to take the place of. The lost stretch is the clusters from A on, B's stays"""
    sc = S.orig.scale / st.NS
    allp = [(t * sc, data, pos) for pos, _e, _ts, blocks in S.orig.clusters(S.orig.first_cluster, S.orig.end, strict=False)
            for tr, t, _k, data, _d in blocks if tr == n]
    i0 = next(i for i, x in enumerate(allp) if x[2] >= S.A)
    ib = next(i for i, x in enumerate(allp) if x[2] >= S.B)
    return allp, i0, ib, next(i for i in range(ib, len(allp)) if st.frame_sync("A_TRUEHD", allp[i][1]))


def encode_start(S, allp, i0, j):
    """seconds into the donor at which the encode of the run's unit j starts: the original's last unit before the gap plus j + 1 units, and the donor's offset"""
    return allp[i0 - 1][0] + (j + 1) / 1200 + S.off - st._mkv_start(S.orig)


def check_run(S, log, ch, cmds, delay):
    """the order plan calls the helpers in and what it gives them, against the original's own units and the donor's offset; returns (track, units, g)"""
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
    tks, got = zip(*aux_of(S, n))
    assert list(got) == us and major(got[0]) and st.thd_check(got[0]) == g["lc"]  # the first join carries thd_open's check bytes
    assert major(got[16]) and st.thd_check(got[16]) != g["lc"]
    assert budget == pytest.approx(S.stats[n][0] / max(S.gap_s * 1200, 1) * N) and sum(map(len, got)) <= budget  # the bytes the original's units took
    # the units: from the first one lost to the one before the original's next major sync, each in the time of the original's own
    allp, i0, ib, js = original_units(S, n)
    assert len(got) == N == js - i0
    assert all(abs(t - S.tk(allp[i0 + j][0])) <= 1 for j, t in enumerate(tks))  # a tick is the original's own, give or take the rounding of its ms
    assert S.lay[n][0] <= tks[0] and S.lay[n][1] > tks[-1]
    # the donor: the encode starts where the donor holds the first unit's sound (it was made delay late), and is as long as the run
    assert abs(S.off - delay) < 0.05 and len(cmds) == 1 + len(finishes)
    for c in cmds:
        assert float(c[c.index("-ss") + 1]) == pytest.approx(encode_start(S, allp, i0, 0), abs=2e-6)
    assert [float(c[c.index("-t") + 1]) for c in cmds[1:]] == [pytest.approx((N + 2) / 1200)] * len(finishes)
    # the seam after: the units of B's cluster before the sync are voided, the sync's check byte is ours
    buf = S.orig._read(S.nxt[0], S.nxt[1] - S.nxt[0])
    at = S.nxt[0] + buf.find(allp[js][1])
    patch = [x for x in S.tvoids if at <= x[0] < at + len(allp[js][1])]
    assert patch and all(x[1] == st.VOID for x in S.tvoids if x not in patch) and len(S.tvoids) - len(patch) == js - ib
    return n, got, g


@pytest.mark.parametrize("skew", [0, 0.005])  # B's cluster opens on a major sync, or some units before one
def test_a_5_1_track_is_opened_then_fitted_and_finished_from_unit_0_in_the_room_of_the_original_s_bytes(av1_ffmpeg, tmp_path, monkeypatch, skew):  # noqa: F811
    orig, donor = files(tmp_path, monkeypatch, FIVE_ONE % 1, delay=0.5, skew=skew)
    cmds = []
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor, cmds)
    assert S is not None, rep
    n, got, g = check_run(S, log, 6, cmds, 0.5)
    assert major(g["sync"]) and len(g["lc"]) == got[0][20] >> 4 and log[2][2][1] == st.THD_BITS[0]


def test_an_original_of_few_bytes_gets_fewer_significant_bits_and_the_note_says_so(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    orig, donor = files(tmp_path, monkeypatch, "volume=0.003,pan=5.1|FL=c0|FR=c0|FC=c0", delay=0.5)
    cmds = []
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor, cmds=cmds)
    assert S is not None, rep
    n, got, _g = check_run(S, log, 6, cmds, 0.5)
    bits = log[2][2][1]
    assert bits < st.THD_BITS[0] and len(log[3:]) > 1
    assert log[-2][4] > log[2][1] >= log[-1][4]  # one try too big for the room, the last fits
    assert any("%d of 24 significant bits" % bits in x for x in S.strat[n]["notes"])


@pytest.mark.parametrize("ac", ["1", "8"])  # the dither wants one expression per channel of ours, whatever the donor has
def test_a_donor_of_another_channel_count_is_dithered_under_a_5_1_track(av1_ffmpeg, tmp_path, monkeypatch, ac):  # noqa: F811
    monkeypatch.setattr(st, "THD_BITS", (16,))
    orig, donor = files(tmp_path, monkeypatch, FIVE_ONE % 1, donor_audio=("-ac", ac, "-c:a", "flac"))
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is not None and log[2][2][1] == 16, rep


def test_a_gap_over_aux_block_s_probes_three_places_and_hands_its_blocks_to_aux_block(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(st, "AUX_BLOCK_S", 1.0)
    monkeypatch.setattr(st, "THD_PROBE_UNITS", 480)
    orig, donor = files(tmp_path, monkeypatch, FIVE_ONE % 1, delay=0.5)
    cmds = []
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor, cmds=cmds)
    assert S is not None, rep
    n = next(t["number"] for t in S.otr if t["codec"] == "A_TRUEHD")
    allp, i0, ib, js = original_units(S, n)
    N = js - i0
    _, budget, (us, bits) = log[2]
    assert len(us) == 3 * 480 and budget == pytest.approx(S.stats[n][0] / (S.gap_s * 1200) * 480 * 3)  # the room of all three probes
    probes = [round((float(c[c.index("-ss") + 1]) - encode_start(S, allp, i0, 0)) * 1200) for c in cmds[1:4]]
    assert all(j % st.THD_MAJOR_UNITS == 0 for j in probes) and probes[0] == 0
    assert [abs(j - N * f) < 16 for j, f in zip(probes, (0, 1 / 3, 2 / 3))] == [True] * 3  # spread over the gap
    assert [(t["number"], i) for t, i in S.aux_enc] == [(n, S.aux_enc[0][1])] and not aux_of(S, n)  # the rest is made as played
    # the blocks: aux_block makes the whole track out of it, each unit where the original's own is
    got = [(x[1], x[2]) for iv in st.aux_block(S, 0, len(S.ivt)) for x in iv if x[0] == n]
    assert len(got) == N and major(got[0][1])
    assert all(abs(t - S.tk(allp[i0 + j][0])) <= 1 for j, (t, _x) in enumerate(got))


def _numbers(S):
    return {t["codec"]: t["number"] for t in S.otr}


def _flat(by, n=None):
    return sorted((x[0], x[1], x[2]) for iv in by for x in iv if n in (None, x[0]))


def _blocks_setup(tmp_path, monkeypatch, skew=0, cut=()):
    monkeypatch.setattr(st, "frame_donor_ok", lambda *a, **k: False)  # the AC-3 is encoded, not copied as frames
    orig, donor = files(tmp_path, monkeypatch, FIVE_ONE % 1, ac3=True, delay=0.5, skew=skew, cut=cut)
    with monkeypatch.context() as m:
        whole, _log, rep = plan(tmp_path, m, orig, donor)  # no viewer ramp: all of it is made in the plan
    assert whole is not None and whole.aux_blocks is None and not whole.aux_enc, rep
    monkeypatch.setattr(st, "live_ramp", lambda a, vt: st.LIVE_RAMP_S)
    return orig, donor, whole


def test_a_short_gap_with_a_ramp_makes_its_plain_sound_as_blocks_and_keeps_a_truehd_gap_of_under_three_probes_whole(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    orig, donor, whole = _blocks_setup(tmp_path, monkeypatch)
    S, _log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is not None, rep
    num = _numbers(S)
    ac3, thd = num["A_AC3"], num["A_TRUEHD"]
    assert S.aux_blocks and [t["number"] for t, _i in S.aux_enc] == [ac3] and S.rmap == {} and not any(S.aux_by)
    assert _flat(S.kept_by, thd) == _flat(whole.aux_by, thd) and _flat(S.kept_by, thd)  # made as before, waiting for its block
    got = [(x[1], x[2]) for iv in st.aux_block(S, 0, len(S.ivt)) for x in iv if x[0] == ac3]
    want = [(x[1], x[2]) for x in _flat(whole.aux_by, ac3)]
    assert len(got) == len(want) > 0 and [d for _t, d in got] == [d for _t, d in want]
    assert all(abs(a[0] - b[0]) <= 1 for a, b in zip(got, want))  # the same packets at the same times


def _thd_blocks(tmp_path, monkeypatch, skew=0):
    """(ramped plan with probes short enough for the 3 s gap to be blocks, the same plan with no ramp (all whole), the TrueHD track's number, log)"""
    monkeypatch.setattr(st, "THD_PROBE_UNITS", 480)
    orig, donor, whole = _blocks_setup(tmp_path, monkeypatch, skew)
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is not None, rep
    assert _numbers(S)["A_TRUEHD"] in [t["number"] for t, _i in S.aux_enc], "the TrueHD track is not made in blocks"
    return S, whole, _numbers(S)["A_TRUEHD"], log, (orig, donor)


def test_a_short_truehd_gap_with_a_ramp_goes_to_blocks_and_without_one_stays_whole(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    S, whole, thd, _log, _f = _thd_blocks(tmp_path, monkeypatch)
    assert thd in [t["number"] for t, _i in S.aux_enc] and S.aux_blocks and not _flat(S.kept_by, thd) and not _flat(S.aux_by, thd)
    assert any("blocks made as played" in x for x in S.strat[thd]["notes"])
    assert not whole.aux_enc and _flat(whole.aux_by, thd)
    assert not any("blocks made as played" in x for x in whole.strat[thd]["notes"])


def test_the_room_check_counts_the_truehd_probes_bytes(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    seen = []
    real = st.room_left
    monkeypatch.setattr(st, "room_left", lambda room, est, secs: seen.append(est) or real(room, est, secs))
    S, _whole, thd, log, _f = _thd_blocks(tmp_path, monkeypatch)
    _budget, (us, _bits) = next(x[1:] for x in log if x[0] == "thd_fit")
    assert seen and min(seen) >= sum(map(len, us)) / (len(us) / 1200)


def test_blocks_that_overfill_an_interval_encode_the_truehd_whole_through_its_own_path(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(st, "THD_PROBE_UNITS", 480)
    orig, donor, whole = _blocks_setup(tmp_path, monkeypatch)
    real, calls = st.room_bytes, []

    def room(*a, **k):
        r = real(*a, **k)
        return (r[0], r[1] - 10 ** 9) if not calls and not calls.append(1) else r
    monkeypatch.setattr(st, "room_bytes", room)
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is not None, rep
    thd = _numbers(S)["A_TRUEHD"]
    assert [x[0] for x in log].count("thd_fit") == 2  # the probes first, then the whole encode
    assert S.aux_blocks is None and not S.aux_enc and len(_flat(S.aux_by, thd)) > 0
    assert _flat(S.aux_by, thd) == _flat(whole.aux_by, thd) and sorted(S.tvoids) == sorted(whole.tvoids)  # units, check byte and voids as a plan without a ramp makes them
    assert not any("blocks made as played" in x for x in S.strat[thd]["notes"]) and len([x for x in S.strat[thd]["notes"] if x.startswith("TrueHD encode of")]) == 1


@pytest.mark.parametrize("skew", [0, 0.003])  # the original's sound 3 ms after its video: the last unit's tick lies on a half-ms tie
def test_a_short_gaps_truehd_blocks_in_any_order_join_into_the_whole_encodes_units_with_its_input_timing(av1_ffmpeg, tmp_path, monkeypatch, skew):  # noqa: F811
    monkeypatch.setattr(st, "PRE_ROLL_S", 0.25)
    monkeypatch.setattr(st, "aux_step_ms", lambda t: 1)
    S, whole, thd, _log, _f = _thd_blocks(tmp_path, monkeypatch, skew)
    n_iv = len(S.ivt)
    assert n_iv >= 3
    got = []
    for k in reversed(range(n_iv)):  # the piece the viewer waits for first is not the first
        got += [x for iv in st.aux_block(S, k, k + 1) for x in iv if x[0] == thd]
    got.sort(key=lambda x: x[1])
    want = sorted((x for iv in whole.aux_by for x in iv if x[0] == thd), key=lambda x: x[1])  # units of a tick keep their order (_flat sorts them by bytes)
    assert len(got) == len(want) > 0  # no unit lost or doubled (their sizes differ with the bit depth and dither of each encode)
    assert all(abs(a[1] - b[1]) <= 1 for a, b in zip(got, want))  # in order, on the original's grid
    assert [x[2][2:4] for x in got] == [x[2][2:4] for x in want]  # each unit's input timing continues the one before
    assert major(got[0][2]) and all(major(x[2]) for x in got[::16])  # syncs every 16 units, from the first


def test_blocks_whose_sound_and_made_packets_overfill_an_interval_are_made_whole_as_before(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    orig, donor, whole = _blocks_setup(tmp_path, monkeypatch)
    real, calls = st.room_bytes, []

    def room(*a, **k):
        r = real(*a, **k)
        return (r[0], r[1] - 10 ** 9) if not calls and not calls.append(1) else r  # the estimate's first look: no interval fits
    monkeypatch.setattr(st, "room_bytes", room)
    S, _log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is not None, rep
    assert S.aux_blocks is None and not S.aux_enc and _flat(S.aux_by) == _flat(whole.aux_by)


def test_a_failing_trial_of_a_block_track_refuses_in_the_plan(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    orig, donor, _whole = _blocks_setup(tmp_path, monkeypatch)
    run = st.audio_run

    def audio_run(cmd, *a, **k):
        if ("-c:a", "ac3") in zip(cmd, cmd[1:]) and float(cmd[cmd.index("-t") + 1]) == 1.0:
            raise st.ToolError("no encoder")
        return run(cmd, *a, **k)
    monkeypatch.setattr(st, "audio_run", audio_run)
    S, _log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is None and "(A_AC3) cannot be encoded" in rep["result"], rep


def test_a_later_block_of_a_long_gap_starts_at_its_own_unit_and_keeps_the_bit_depth(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(st, "AUX_BLOCK_S", 1.0)
    monkeypatch.setattr(st, "PRE_ROLL_S", 0.25)  # the gap is 3 s: the default pre-roll and step (15 s for TrueHD) would start every block's encode at the gap's first unit
    monkeypatch.setattr(st, "aux_step_ms", lambda t: 1)
    monkeypatch.setattr(st, "THD_PROBE_UNITS", 480)
    orig, donor = files(tmp_path, monkeypatch, "volume=0.003,pan=5.1|FL=c0|FR=c0|FC=c0", delay=0.5)
    cmds = []
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor, cmds=cmds)
    assert S is not None, rep
    n = next(t["number"] for t in S.otr if t["codec"] == "A_TRUEHD")
    allp, i0, _ib, _js = original_units(S, n)
    bits, k = log[2][2][1], len(S.ivt) // 2
    assert bits < st.THD_BITS[0] and k >= 1
    del cmds[:]
    assert st.aux_block(S, k, len(S.ivt))
    c = cmds[-1]  # the block's encode
    j = round((float(c[c.index("-ss") + 1]) - encode_start(S, allp, i0, 0)) * 1200)
    assert j > 0 and j % st.THD_MAJOR_UNITS == 0  # its own start, on a major sync, not the gap's first unit
    assert abs(j / 1200 - (S.secs(S.lay[n][2][k] - S.tol - S.lay[n][0]) - st.PRE_ROLL_S)) < 0.05
    assert "/%d" % (1 << (bits - 1)) in c[c.index("-af") + 1]  # the bit depth the probes chose


def seven_one(syn, secs):
    """a plain 7.1 original of secs seconds: the stored merged units over and over, each with the timing that continues the one before"""
    e5, e4, _ref = syn
    grp = st.thd_units(pk_of(e5, 1) + pk_of(e4, 2), 18, 8, e5[0][:11] + b"\x4f" + e5[0][12:])[:16]
    return [st.truehd_retime(grp[i % 16], i * 40 & 0xFFFF) for i in range(secs * 1200)]


def test_a_7_1_track_takes_the_originals_plain_7_1_sync_and_merges_two_encodes(av1_ffmpeg, synthetic, tmp_path, monkeypatch):  # noqa: F811
    orig_units = seven_one(synthetic, 18)
    real = st.thd_units

    def units(pk, cnt, ch, sync):
        try:
            return real(pk, cnt, ch, sync)
        except st.ToolError as e:  # an ffmpeg that writes 5.1 as one substream (the sandbox's 5.1): the recorded merged units stand in for the merge, which test_truehd_encode covers
            if "one substream" not in str(e):
                raise
            return [orig_units[i % 16] for i in range(cnt)]
    monkeypatch.setattr(st, "thd_units", units)
    orig, donor = files(tmp_path, monkeypatch, orig_units, ac3=True, delay=0.5)
    cmds = []
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor, cmds=cmds)
    _, och, g = log[0]
    assert och == 8 and major(g["sync"]) and int.from_bytes(g["sync"][10:12], "big") & 0x1FFF == st.THD_71  # opened with the original's own sync
    assert S is not None, rep
    n, got, g = check_run(S, log, 8, cmds, 0.5)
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
    orig, donor = files(tmp_path, monkeypatch, o8, ac3=True, gate="8-channel major sync assigns channels")  # the offload keeps such a file local
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is None and "cannot be encoded: the original's 8-channel major sync assigns channels" in rep["result"], rep
    assert [x[0] for x in log] == ["thd_open"]  # no encode of the donor: not the probe, not a fit


def test_a_7_1_original_whose_sound_starts_after_the_first_2_s_is_not_refused_by_the_gate(av1_ffmpeg, synthetic, tmp_path, monkeypatch):  # noqa: F811
    files(tmp_path, monkeypatch, seven_one(synthetic, 18), ac3=True, skew=2.5)  # files() asserts the gate says None


def test_an_8_channel_original_without_cues_is_refused_without_reading_its_sound(av1_ffmpeg, synthetic, tmp_path, monkeypatch):  # noqa: F811
    orig, _donor = files(tmp_path, monkeypatch, seven_one(synthetic, 18), ac3=True)
    nocue = str(tmp_path / "nocue.mkv")
    _ff("-i", orig, "-map", "0", "-c", "copy", "-live", "1", nocue)
    monkeypatch.setattr(st, "window_packets", lambda *a, **k: pytest.fail("the gate read the file before its cue checks"))
    assert "video cues" in st.rebuild_blockers(nocue)


def test_a_donor_whose_sound_ends_before_the_gap_does_is_refused_not_played_silent(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    orig, donor = files(tmp_path, monkeypatch, FIVE_ONE % 1, cut=("-t", "14.5"))
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is None and "(A_TRUEHD) cannot be encoded: the encoder's packets are not whole TrueHD units from a major sync (" in rep["result"], rep


def test_a_donor_of_another_rate_is_made_into_units_of_the_originals(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    orig, donor = files(tmp_path, monkeypatch, FIVE_ONE % 1, donor_audio=("-ac", "2", "-ar", "44100", "-c:a", "ac3"))
    cmds = []
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor, cmds=cmds)
    assert S is not None, rep
    n, got, g = check_run(S, log, 6, cmds, 0)
    assert all(x[8] >> 4 == 0 for x in got if major(x))  # 48000 Hz, the sampling rate code of the original's


def test_a_donor_of_another_rate_fits_a_small_room_at_fewer_bits(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    orig, donor = files(tmp_path, monkeypatch, "volume=0.003,pan=5.1|FL=c0|FR=c0|FC=c0", donor_audio=("-ac", "2", "-ar", "44100", "-c:a", "ac3"))
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)  # the rate converted after the dither gave larger encodes at fewer bits: never a fit
    assert S is not None and log[2][2][1] < st.THD_BITS[0], rep


def test_a_5_channel_original_is_refused_without_reading_its_sound(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    orig, _donor = files(tmp_path, monkeypatch, "volume=1,pan=5.0(side)|FL=c0|FR=c0|FC=c0|SL=c0|SR=c0", ac3=True, gate="only 2, 6 and 8 are rebuilt")
    monkeypatch.setattr(st, "window_packets", lambda *a, **k: pytest.fail("the gate read the sound of a layout it refuses"))
    assert "only 2, 6 and 8 are rebuilt" in st.rebuild_blockers(orig)


def test_the_first_copied_dts_frame_is_kept_when_the_gap_s_edge_was_worked_out_a_little_late(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    """a laced block's frames are counted in whole ms (11 for a 10.67 ms DTS frame): the edge of an unreadable gap lands up to 3 ms late"""
    orig, donor = files(tmp_path, monkeypatch, "aformat=channel_layouts=stereo", enc="dca",
                        donor_audio=("-af", "volume=0.97,aformat=channel_layouts=stereo", "-strict", "-2", "-c:a", "dca"))
    real, edge = st.aux_layout, []

    def late(*a, **k):
        r = real(*a, **k)
        lo, hi, starts = r[2]
        edge.append(lo)
        r[2] = (lo + 3, hi, [lo + 3, *starts[1:]])
        return r
    monkeypatch.setattr(st, "aux_layout", late)
    S, _log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S and edge, rep
    assert S.strat[2]["strategy"] == "frames", S.strat[2]
    ts = [t for t, _d in aux_of(S, 2)]
    assert abs(ts[0] - edge[0]) <= 1 and all(10 <= b - a <= 11 for a, b in zip(ts, ts[1:])), ts[:4]


def test_the_blocks_set_the_originals_next_sync_the_check_byte_the_whole_path_does(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    S, whole, thd, _log, _f = _thd_blocks(tmp_path, monkeypatch)
    assert whole.tvoids and sorted(x[0] for x in S.tvoids) == sorted(x[0] for x in whole.tvoids)  # the same bytes patched (the byte's value follows the dither)


def test_a_donor_whose_sound_ends_in_the_last_third_of_a_blocks_gap_is_refused_in_the_plan(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(st, "THD_PROBE_UNITS", 480)
    monkeypatch.setattr(st, "frame_donor_ok", lambda *a, **k: False)
    orig, donor = files(tmp_path, monkeypatch, FIVE_ONE % 1, delay=0.5, cut=("-t", "16"))  # its sound ends about 2.85 s into the 3 s gap, after the last probe
    monkeypatch.setattr(st, "live_ramp", lambda a, vt: st.LIVE_RAMP_S)
    S, _log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is None and "(A_TRUEHD) cannot be encoded" in rep["result"], rep


def test_a_quiet_interval_does_not_send_the_truehd_blocks_back_to_the_whole_encode(av1_ffmpeg, tmp_path, monkeypatch):  # noqa: F811
    seen = []
    real = st.room_left
    monkeypatch.setattr(st, "room_left", lambda room, est, secs: seen.append(est) or real(room, est, secs))
    real_plan, real_run = st.plan, st.audio_run
    S, _whole, thd, _log, (orig, donor) = _thd_blocks(tmp_path, monkeypatch)
    monkeypatch.setattr(st, "plan", real_plan)  # plan() wraps them again
    monkeypatch.setattr(st, "audio_run", real_run)
    avg = seen[0]  # the estimate the first plan charged every interval
    monkeypatch.setattr(st, "room_left", lambda room, est, secs: st.ROOM_MIN - 1 if est == avg else st.ROOM_MIN)  # the average fails, the real bytes fit
    S, _log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is not None and thd in [t["number"] for t, _i in S.aux_enc] and S.aux_blocks, rep



def test_an_end_that_cannot_be_joined_is_refused_before_any_sound_is_made(tmp_path, monkeypatch, av1_ffmpeg):  # noqa: F811
    """each refused end is another try one cue on: with the sound encoded first a viewer waited 197 s for 15 of them (Turbo)"""
    orig, donor = files(tmp_path, monkeypatch, FIVE_ONE % 0.3)
    real = st.junction_at_b
    monkeypatch.setattr(st, "junction_at_b", lambda *a, **k: (*real(*a, **k)[:3], "the end cannot be joined"))
    S, log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is None and "the end cannot be joined" in json.dumps(rep) and log == []


def test_a_stand_in_for_a_language_the_donor_lacks_leaves_that_track_to_ours_of_its_language(monkeypatch):
    """the choice as plan() makes it: por gets the donor's English for want of its own, and our English still gets the main track, not the commentary"""
    snd = lambda lang, title="": {"codec_type": "audio", "codec_name": "ac3", "channels": 6, "tags": {"language": lang, "title": title}}  # noqa: E731
    streams, used, got = [snd("eng"), snd("eng", "Track 2")], set(), []
    for lang in ("por", "eng"):
        i, note = st.pick_stream(streams, "audio", lang, used, "ac3", och=6)
        if not note:
            used.add(i)
        got.append(i)
    assert got == [0, 0]
