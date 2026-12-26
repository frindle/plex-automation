"""HE-AAC rebuilds encode with the standalone fdkaac (real SBR, no LC stretch between the original's SBR frames);
without it, or when its ADTS does not name the original's config, an SBR/PS track is refused rather than encoded as LC."""
from array import array

import pytest

from tiering.offload import stitch as st


def _asc(aot, rate_i, ch, ext_i=None, inner=2):
    bits = format(aot, "05b") + format(rate_i, "04b") + format(ch, "04b")
    if ext_i is not None:
        bits += format(ext_i, "04b") + format(inner, "05b")
    bits += "0" * (-len(bits) % 8)
    return int(bits, 2).to_bytes(len(bits) // 8, "big")


def _t(ch=2, aot=5):
    return {"codec": "A_AAC", "ch": ch, "rate": 24000, "orate": 48000, "bits": None, "private": _asc(aot, 6, 2 if ch == 2 else 6, 3)}


def _adts(frames, aot=2, sfi=6, ch=2):
    out = b""
    for f in frames:
        n = 7 + len(f)
        out += bytes([0xFF, 0xF1, ((aot - 1) << 6) | (sfi << 2) | (ch >> 2), ((ch & 3) << 6) | (n >> 11), (n >> 3) & 255,
                      ((n & 7) << 5) | 0x1F, 0xFC]) + f
    return out


@pytest.fixture(autouse=True)
def _fresh():
    st._PROBED.clear()
    yield
    st._PROBED.clear()


def test_profile_follows_the_originals_extension():
    assert st.fdk_profile(_t(aot=5)) == 5
    assert st.fdk_profile(_t(aot=29)) == 29
    lc = {"codec": "A_AAC", "ch": 2, "rate": 48000, "private": _asc(2, 3, 2)}
    assert st.fdk_profile(lc) is None


def test_adts_frames_split_and_drop_a_cut_last_frame():
    b = _adts([b"abc", b"defgh"]) + _adts([b"zz"])[:-1]
    fr = st.adts_frames(b)
    assert [f for f, _ in fr] == [b"abc", b"defgh"] and fr[0][1] == (2, 24000, 2)
    with pytest.raises(ValueError):
        st.adts_frames(b"\x00" * 20)


def test_fdkaac_runs_niced_on_one_core_and_alone(monkeypatch):
    seen = []

    def fake_run(cmd, **kw):
        seen.append((cmd, kw, bool(getattr(st._audio_tl, "depth", 0))))
        return type("R", (), {"returncode": 0, "stderr": b""})()
    monkeypatch.setattr(st.subprocess, "run", fake_run)
    monkeypatch.setattr(st.shutil, "which", lambda n: "/usr/bin/" + n)
    st._bounded(st.fdk_cmd(5, 64000, "a.wav", "a.aac"), "fdkaac", 30, True)
    cmd, kw, held = seen[0]
    assert cmd[:3] == ["ionice", "-c", "3"] and cmd[3] == "fdkaac" and held and callable(kw["preexec_fn"])
    assert cmd[4:] == ["-S", "-p", "5", "-s", "2", "-b", "64000", "-f", "2", "-o", "a.aac", "a.wav"]
    assert "-m" in st.fdk_cmd(29, 0, "a.wav", "a.aac", vbr=True)


def test_without_fdkaac_an_sbr_track_is_refused_not_encoded_as_lc(monkeypatch):
    monkeypatch.setattr(st.shutil, "which", lambda n: None)
    opts, why = st.enc_opts(_t())
    assert opts is None and "fdkaac" in why and st.audio_blocker(_t()) == why


def _stub(monkeypatch, adts, delay=2000, swap=False):
    """fdkaac writes `adts`; ffmpeg's decode of it puts each channel's click `delay` samples late"""
    monkeypatch.setattr(st.shutil, "which", lambda n: "/usr/bin/" + n)

    def bounded(cmd, name, timeout, check):
        open(cmd[-2], "wb").write(adts)
        return type("R", (), {"returncode": 0, "stderr": b""})()

    def r_(cmd, timeout=None):
        if cmd[-1].endswith(".pcm"):
            a = array("h", [0] * (48000 * 2))
            for c in range(2):
                a[(4800 * (c + 1) + delay) * 2 + (1 - c if swap else c)] = 20000
            open(cmd[-1], "wb").write(a.tobytes())
    monkeypatch.setattr(st, "_bounded", bounded)
    return r_


def test_probe_passes_and_measures_the_delay(monkeypatch):
    stub, cmds = _stub(monkeypatch, _adts([b"x"] * 3)), []
    info, why = st.fdk_info(_t(), lambda c, timeout=None: (cmds.append(c), stub(c, timeout)))
    assert any("exprs='" in x for c in cmds for x in c)  # the click expressions hold commas: unquoted they split the filter chain
    assert why is None and info == {"profile": 5, "delay_ms": round(2000 * 1000 / 48000), "delay_s": 2000 / 48000}


def test_he_aac_above_48_khz_output_is_blocked_and_48_khz_is_not(monkeypatch):
    info, why = st.fdk_info(dict(_t(), private=_asc(5, 3, 2, 0)), _stub(monkeypatch, _adts([b"x"] * 3)))  # core 48 kHz, SBR out 96 kHz
    assert info is None and "no clean join" in why
    assert st.fdk_info(_t(), _stub(monkeypatch, _adts([b"x"] * 3)))[1] is None


def test_probe_refuses_an_adts_that_is_not_the_originals_config(monkeypatch):
    info, why = st.fdk_info(_t(), _stub(monkeypatch, _adts([b"x"] * 3, sfi=3)))
    assert info is None and "fdkaac writes" in why


def test_a_probe_the_machine_failed_is_run_again_and_not_kept_as_the_formats_answer(monkeypatch):
    # a timeout of the niced probe on a busy box was kept for the life of the daemon: every file with that audio
    # "not rebuildable" until the restart
    lc = {"codec": "A_AAC", "ch": 2, "rate": 48000, "bits": None, "private": _asc(2, 3, 2)}
    runs = []

    def run_(cmd, timeout=None):
        runs.append(cmd)
        if len(runs) == 1:
            raise st.ToolError("ffmpeg still running after 60 s")
        st.aac_mkv(cmd[-1], lc, [(0, b"x")])
    opts, why = st.enc_opts(lc, run_)
    assert opts is None and "cannot make" in why
    assert st.enc_opts(lc, run_) == (None, why) and len(runs) == 1  # kept a minute, as gpu_opens keeps its answer
    monkeypatch.setattr(st, "PROBE_RECHECK_S", 0.0)
    assert st.enc_opts(lc, run_) == (["-profile:a", "aac_low"], None) and len(runs) == 2
    assert st.enc_opts(lc, run_)[1] is None and len(runs) == 2  # an answer about the format stays

    def down(cmd, timeout=None):
        raise st.ToolError("ffmpeg still running after 60 s")
    monkeypatch.setattr(st.shutil, "which", lambda n: "/usr/bin/" + n)
    info, why = st.fdk_info(_t(), down)
    assert info is None and "cannot encode here" in why
    stub = _stub(monkeypatch, _adts([b"x"] * 3))
    assert st.fdk_info(_t(), stub)[1] is None  # the next look (PROBE_RECHECK_S is 0 here) runs it again
    monkeypatch.setattr(st, "PROBE_RECHECK_S", 60.0)
    info, why = st.fdk_info(_t(), _stub(monkeypatch, _adts([b"x"] * 3, sfi=3)))
    assert info is not None and why is None  # and what it found stays


def test_probe_refuses_channels_that_come_back_swapped(monkeypatch):
    info, why = st.fdk_info(_t(), _stub(monkeypatch, _adts([b"x"] * 3), swap=True))
    assert info is None and "channels" in why


def test_packet_times_stay_on_the_frame_grid_and_the_rest_of_the_delay_moves_the_audio(monkeypatch):
    monkeypatch.setattr(st, "fdk_info", lambda t, r=None: ({"profile": 5, "delay_ms": 50}, None))
    fed = []
    monkeypatch.setattr(st, "audio_run", lambda *a, **k: fed.append(a[0]))
    monkeypatch.setattr(st, "_bounded", lambda cmd, *a: (open(cmd[-2], "wb").write(_adts([b"a", b"b", b"c"])),
                                                         type("R", (), {"returncode": 0, "stderr": b""})())[1])
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        pk = st.fdk_encode(_t(), "r.mkv", 0, 1.0, 10.0, 64000, d)
    assert [round(x[0], 3) for x in pk] == [-0.043, 0.0, 0.043]  # 50 ms: one frame (42.7 ms) off the packets
    assert "1.007" in " ".join(map(str, fed[0]))  # and the other 7.3 ms is audio the encoder is given later
    assert pk[0][1] == b"a" and pk[0][2] == 1024 / 24000


def test_player_mkv_holds_the_frames_under_the_originals_codec_private(tmp_path):
    t, p = _t(), str(tmp_path / "p.mkv")
    st.aac_mkv(p, t, [(0, b"aa"), (43, b"bb"), (85, b"cc")])
    m = st.MkvLayout(p)
    assert m.tracks[1]["private"] == t["private"] and m.tracks[1]["ch"] == 2 and m.tracks[1]["codec"] == "A_AAC"
    got = [(x[1], x[3]) for _p, _e, _ts, bl in m.clusters(m.first_cluster, m.end, strict=False) for x in bl]
    assert got == [(0, b"aa"), (43, b"bb"), (85, b"cc")]
    with pytest.raises(st.ToolError):
        st.aac_mkv(p, dict(t, private=b""), [])


def test_pcm_agrees_only_where_two_histories_no_longer_matter():
    fl = 8
    a = array("h", [5] * (fl * 10))
    assert st.pcm_agrees(a, array("h", a), fl)
    b = array("h", a)
    b[fl * 6 + 2] += 300  # one frame, well past the first three, differs
    assert not st.pcm_agrees(a, b, fl)
    c = array("h", a)
    c[fl + 1] += 300  # the first frames differ (overlap, filter memory): allowed
    assert st.pcm_agrees(a, c, fl)
    assert not st.pcm_agrees(a[:fl * 5], a[:fl * 5], fl)  # too short to judge
    assert st.pcm_agrees(array("h", [9, 9, 9]) + a, a + array("h", []), fl, skip=3) in (True, False)  # tails align, no crash


def _seam_world(monkeypatch, header, silent=False):
    """frames are (seconds, bytes): b"e.." encoded, b"H" an original frame with an SBR header, b"o" one without. A decoder given
    encoded frames and then an original frame without a header errors (or, silent, decodes to other samples by history)"""
    fl, calls = 2 * 1024 * 48000 // 24000, []

    def pcm(t, frames, d):
        calls.append(len(frames))
        hist = sum(f[1][1] if len(f[1]) > 1 else 0 for f in frames if f[1][:1] == b"e")
        first = next((f[1] for f in frames if f[1][:1] in (b"H", b"o")), b"")
        bad = any(f[1][:1] == b"e" for f in frames) and first[:1] != b"H"
        out = array("h")
        for f in frames:
            out += array("h", [(len(f[1]) + (hist * 3701 if bad and silent else 0)) % 9000] * fl)
        return out, (["[aac] env_facs_q 255 is invalid"] if bad and not silent else [])
    monkeypatch.setattr(st, "aac_pcm", pcm)
    enc = [(8.0 + i * 1024 / 24000, b"e" + bytes([i % 7 + 1])) for i in range(160)]
    orig = [(10.0 + i * 1024 / 24000, (b"H" if i == header else b"o") + bytes(i % 3)) for i in range(120)]
    return enc, orig, calls


def test_the_encode_runs_to_the_first_original_frame_that_decodes_clean(monkeypatch):
    enc, orig, calls = _seam_world(monkeypatch, 5)
    assert st.fdk_seam(_t(), enc, orig, "d") == (5, None)
    # a frame with a header from the start needs no extension, and costs two decodes
    enc, orig, calls = _seam_world(monkeypatch, 0)
    assert st.fdk_seam(_t(), enc, orig, "d") == (0, None) and len(calls) == 2


def test_a_decode_with_no_error_but_other_samples_after_another_history_is_not_clean(monkeypatch):
    enc, orig, _c = _seam_world(monkeypatch, 4, silent=True)
    assert st.fdk_seam(_t(), enc, orig, "d") == (4, None)


def test_no_clean_frame_within_the_cap_refuses(monkeypatch):
    enc, orig, _c = _seam_world(monkeypatch, 100)  # 100 frames is 4.3 s past B: beyond SEAM_CAP_S
    k, why = st.fdk_seam(_t(), enc, orig, "d")
    assert k is None and "within 3 s of B" in why
    assert st.fdk_seam(_t(), enc, orig, "d", 6.0) == (100, None)  # a laced track's reach (SEAM_CAP_LACED_S) is longer
    # and no encoded audio before the seam to decode against
    k, why = st.fdk_seam(_t(), [], orig, "d")
    assert k is None and "no encoded audio" in why


def test_pcm_agrees_looks_only_at_the_frames_both_decodes_share():
    from array import array
    fl = 4
    same = array("h", [5, 6, 7, 8] * 15)
    a = array("h", [1] * 40) + same  # other frames before the shared stretch
    b = array("h", [900] * 40) + same
    assert not st.pcm_agrees(a, b, fl)
    assert st.pcm_agrees(a, b, fl, last=15)


def test_every_frame_of_a_laced_block_is_compared(monkeypatch):
    seen = []
    monkeypatch.setattr(st, "aac_pcm", lambda t, frames, d: ([], []))
    monkeypatch.setattr(st, "pcm_agrees", lambda a, b, fl, last: seen.append(last) or True)
    lace = st.Laced(bytes([7]) + b"o" * 8)  # eight frames: the lace header starts with their number less one
    lace.lace = 0x06
    enc = [(8.0 + i * 1024 / 24000, b"e") for i in range(160)]
    assert st.fdk_seam(_t(), enc, [(10.0 + i * 8 * 1024 / 24000, lace) for i in range(40)], "d") == (0, None)
    assert seen == [st.SEAM_WIN * 8]


def test_seam_a_moves_early_to_the_first_clean_start():
    tried = []

    def trial(k):
        tried.append(k)
        return [] if k >= 5 else ["env_facs_q 255 is invalid"]
    assert st.head_search(trial) == (5, None) and tried == [0, 1, 2, 3, 4, 5]
    assert st.head_search(lambda k: [], 64) == (0, None)


def test_seam_a_refuses_when_no_start_is_clean_within_the_cap():
    n = []
    k, why = st.head_search(lambda k: n.append(k) or ["env_facs_q 255 is invalid"], 64)
    assert k is None and len(n) == 65 and "64 frames" in why and "env_facs_q" in why
    assert st.head_search(lambda k: [] if k == 65 else ["e"], 64)[0] is None


def _laced(n):
    b = st.Laced(bytes([n - 1]) + b"o" * 8)
    b.lace = 0x04
    return b


def test_the_encode_before_a_gap_falls_on_the_frames_of_laced_blocks():
    f = 1024 / 22050  # 46.44 ms: eight are 371.5 ms, eight whole-ms frames 368
    fr = [(round(k * 8 * f * 1000), round(k * 8 * f * 1000) / 1000, _laced(8), k * 100, k * 100 + 100) for k in range(60)]
    lo = round(st.block_end(fr[-1][1], fr[-1][2], f), 3)
    assert lo == pytest.approx(60 * 8 * f, abs=0.0011) and st.block_end(1.0, b"one frame", f) == 1.0 + f
    kmax, M = st.head_reach(fr, lo, f, 1000.0, 0)
    enc = [(lo - M * f + i * f, b"e") for i in range(M + 30)]
    for k in range(1, kmax + 1):
        run = st.head_run(fr, enc, fr[-k][1], f)
        assert run and abs(next(x[0] for x in run if x[1] == b"e") - fr[-k][1]) < 0.002  # the frame of the cut itself
    late = [e for e in enc if abs(e[0] - fr[-3][1]) > 0.002]
    assert st.head_run(fr, late, fr[-3][1], f) is None  # a hole of one frame at the join never passes


def test_the_join_before_a_gap_keeps_to_the_replacements_sound_and_out_of_another_stretch():
    f = 1024 / 24000
    fr = [(k, k * f, b"o", k * 100, k * 100 + 100) for k in range(20)]
    lo = 20 * f
    assert st.head_reach(fr, lo, f, 1000.0, 0) == (16, 24)  # a track with few blocks before the gap is tried on those
    assert st.head_reach(fr, lo, f, 5.6 * f, 0) == (16, 5)  # the encode starts where the replacement does, not before
    assert st.head_reach(fr, lo, f, 1000.0, 1700) == (3, 11)  # blocks 17, 18, 19 lie after the other stretch
    assert st.head_reach(fr, lo, f, 1000.0, 2000)[0] == 0
    with pytest.raises(st.ToolError):
        st.head_reach(fr, lo, f, -0.1, 0)
