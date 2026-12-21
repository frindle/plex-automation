import pytest

from tiering.offload import audunit as au


def ac3(code=10, fscod=0, fill=1):
    n = au._AC3_WORDS[code][fscod] * 2
    return b"\x0b\x77\0\0" + bytes([fscod << 6 | code, 8 << 3]) + bytes([fill]) * (n - 6)


def eac3(words, strmtyp=0, fill=2):
    return (b"\x0b\x77" + bytes([strmtyp << 6 | (words - 1) >> 8, (words - 1) & 0xFF, 0, 16 << 3])
            + bytes([fill]) * (words * 2 - 6))


def truehd(words, fill=3):
    return bytes([words >> 8 & 0xF, words & 0xFF, 0, 0]) + bytes([fill]) * (words * 2 - 4)


def dts(n, fill=4, ext=0):
    core = b"\x7f\xfe\x80\x01" + bytes([0, (n - 1) >> 12 & 3, (n - 1) >> 4 & 0xFF, (n - 1) << 4 & 0xF0]) + bytes([fill]) * (n - 8)
    if not ext:
        return core
    v = 8 << 29 | (ext - 1) << 13  # 8 user, 2 index, 1 type bits, then an 8-bit header size, a 16-bit frame size
    return core + b"\x64\x58\x20\x25" + v.to_bytes(6, "big") + bytes(ext - 10)


def test_ac3_and_eac3_units():
    fr = [ac3(10, 0), ac3(14, 1), eac3(768), eac3(100, 1, 5), eac3(768)]
    assert [len(u) for u in au.split("A_AC3", b"".join(fr[:2]))] == [len(fr[0]), len(fr[1])]
    u = au.split("A_EAC3", b"".join(fr[2:]))
    assert len(u) == 2 and len(u[0]) == 768 * 2 + 200  # the dependent frame belongs to the unit before it


def test_truehd_units_and_regroup():
    us = [truehd(40 + i, i) for i in range(5)]
    assert au.split("A_TRUEHD", b"".join(us)) == us
    assert au.split("A_TRUEHD", b"".join(us[2:])) == us[2:]  # a different muxer's block starts elsewhere


def test_dts_core_and_extension():
    a = dts(512, 1)
    b = dts(512, 2, ext=300)
    assert [len(u) for u in au.split("A_DTS", a + b + a)] == [512, 812, 512]


def test_cut_short_and_garbage():
    with pytest.raises(au.UnitError):
        au.split("A_TRUEHD", truehd(40)[:-2])
    with pytest.raises(au.UnitError):
        au.split("A_AC3", b"\0" * 10)


def test_best_shift_ignores_regrouping_and_counts_share():
    a = au.hashes([bytes([i]) * 8 for i in range(100)])
    d = a[30:] + au.hashes([b"x%d" % i for i in range(20)])
    s, share = au.best_shift(a[40:70], d)
    assert (s, share) == (10, 1.0)
    assert au.best_shift(a[:10], d)[1] == 0.0


def test_group_hashes_phase():
    us = [bytes([i]) * 4 for i in range(10)]
    g = au.group_hashes(us, 4, 1)
    assert len(g) == 2 and g[0] == au.group_hashes(us[1:], 4)[0]


def test_audio_alike_ranks_same_source_first():
    from tiering.offload.qualify import audio_alike
    own = "Movie.2019.2160p.BluRay.REMUX.HEVC.TrueHD.Atmos.7.1-A"
    assert audio_alike("Movie 2019 1080p BluRay Remux AVC TrueHD Atmos 7.1-B", own) > audio_alike(
        "Movie.2019.1080p.WEB-DL.DDP5.1.H264-C", own)
