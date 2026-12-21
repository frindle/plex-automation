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
        seen.append((cmd, kw, st._audio_lock.locked()))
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
    assert why is None and info == {"profile": 5, "delay_ms": round(2000 * 1000 / 48000)}


def test_probe_refuses_an_adts_that_is_not_the_originals_config(monkeypatch):
    info, why = st.fdk_info(_t(), _stub(monkeypatch, _adts([b"x"] * 3, sfi=3)))
    assert info is None and "fdkaac writes" in why


def test_probe_refuses_channels_that_come_back_swapped(monkeypatch):
    info, why = st.fdk_info(_t(), _stub(monkeypatch, _adts([b"x"] * 3), swap=True))
    assert info is None and "channels" in why


def test_packet_times_are_whole_ms_less_the_delay(monkeypatch):
    monkeypatch.setattr(st, "fdk_info", lambda t, r=None: ({"profile": 5, "delay_ms": 50}, None))
    monkeypatch.setattr(st, "audio_run", lambda *a, **k: None)
    monkeypatch.setattr(st, "_bounded", lambda cmd, *a: (open(cmd[-2], "wb").write(_adts([b"a", b"b", b"c"])),
                                                         type("R", (), {"returncode": 0, "stderr": b""})())[1])
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        pk = st.fdk_encode(_t(), "r.mkv", 0, 1.0, 10.0, 64000, d)
    assert [round(x[0], 3) for x in pk] == [-0.05, round(1024 / 24000 - 0.05, 3), round(2 * 1024 / 24000 - 0.05, 3)]
    assert pk[0][1] == b"a" and pk[0][2] == 1024 / 24000
