import pytest

from tiering.offload import mp4audio as ma


def _bits(b):
    return "".join(format(x, "08b") for x in b)


def _aac(nbits):
    """a toy raw_data_block: nbits of payload ending in the END element, zero padded"""
    body = ("10" * nbits)[:nbits]
    s = body + "111"
    s += "0" * (-len(s) % 8)
    return bytes(int(s[i:i + 8], 2) for i in range(0, len(s), 8))


def _walk(frame):
    return _bits(frame).rstrip("0")


@pytest.mark.parametrize("nbits", [5, 8, 13, 21, 64, 101])
def test_aac_pad_lands_on_every_size_and_keeps_end_last(nbits):
    f = _aac(nbits)
    for size in range(len(f), len(f) + 700, 1):
        g = ma.pad_aac(f, size)
        assert g is not None and len(g) == size
        e = _walk(g)
        assert e.endswith("111")
        # the original's own bits come first, unchanged
        assert _bits(g).startswith(_bits(f)[:nbits])


def test_aac_pad_is_a_fil_element_the_decoder_skips():
    f = _aac(40)
    g = ma.pad_aac(f, len(f) + 3)
    s = _bits(g)
    p = 40
    assert s[p:p + 3] == "110"  # ID_FIL
    cnt = int(s[p + 3:p + 7], 2)
    assert s[p + 7:p + 11] == "0000"  # EXT_FILL, fill nibble 0
    assert s[p + 7 + 8 * cnt:p + 10 + 8 * cnt] == "111"  # END follows the payload
    assert ma.pad_aac(f, len(f) - 1) is None


def test_aac_pad_with_an_escape_count():
    f = _aac(16)
    g = ma.pad_aac(f, len(f) + 100)
    s = _bits(g)
    assert s[16:19] == "110" and s[19:23] == "1111"  # count 15: an escape byte follows
    cnt = 14 + int(s[23:31], 2)
    assert s[31 + 8 * cnt:34 + 8 * cnt] == "111"


def _opus_parse(p):
    toc = p[0]
    assert toc & 3 == 3
    n = p[1]
    assert n & 0x3F == 1 and not n & 0x80
    if not n & 0x40:
        return toc & 0xFC, p[2:], b""
    i, pad = 2, 0
    while p[i] == 255:
        pad += 254
        i += 1
    pad += p[i]
    i += 1
    return toc & 0xFC, p[i:len(p) - pad], p[len(p) - pad:]


@pytest.mark.parametrize("size", [42, 43, 44, 100, 296, 297, 298, 600, 1275])
def test_opus_pad_makes_a_code_3_packet_of_the_size_with_the_same_frame(size):
    pkt = bytes([0xFC]) + bytes(range(40))
    g = ma.pad_opus(pkt, size)
    assert len(g) == size
    toc, frame, pad = _opus_parse(g)
    assert toc == 0xFC and frame == pkt[1:] and not any(pad)


def test_opus_pad_refuses_a_multi_frame_or_too_big_packet():
    assert ma.pad_opus(bytes([0xFD]) + bytes(10), 40) is None
    assert ma.pad_opus(bytes([0xFC]) + bytes(50), 40) is None
    assert ma.pad_opus(b"\xfc\x01", 2) == b"\xfc\x01"


def test_fit_for_ac3_wants_the_exact_size():
    assert ma.fit("ac3", b"x" * 10, 10) == b"x" * 10 and ma.fit("ac3", b"x" * 10, 11) is None


def test_entry_info_takes_only_what_can_be_made_again():
    asc = bytes([0x11, 0x90])  # AAC-LC (2), 48 kHz, stereo
    esds = bytes(4) + bytes([3, 25, 0, 1, 0, 4, 17, 0x40, 0x15] + [0] * 11 + [5, 2]) + asc
    assert ma.entry_info(b"mp4a", {b"esds": esds}, 2, 48000)["key"] == "aac"
    he = bytes([0x2B, 0x92])  # type 5: SBR
    assert ma.entry_info(b"mp4a", {b"esds": esds[:-2] + he}, 2, 48000) is None
    assert ma.entry_info(b"mp4a", {b"esds": esds}, 2, 24000) is None  # half rate: SBR may hide
    assert ma.entry_info(b"ac-3", {b"dac3": bytes([0x10, 0x3D, 0xC0])}, 6, 48000)["key"] == "ac3"
    assert ma.entry_info(b"ac-3", {b"dac3": bytes([0x20, 0, 0])}, 6, 48000) is None  # bsid 16: E-AC-3 numbering
    joc = bytes([0x03, 0xC0, 0x20, 0x00, 0x00, 0x01, 0x00])
    assert ma.entry_info(b"ec-3", {b"dec3": joc}, 6, 48000) is None
    assert ma.entry_info(b"fLaC", {}, 2, 48000) is None


def test_a_track_the_donor_lacks_takes_its_first_sound_track_not_silence():
    orig = {1: {"ordinal": 0, "lang": "eng"}, 2: {"ordinal": 1, "lang": "eng"}}  # main + commentary
    donor = [{"codec_type": "video"}, {"codec_type": "audio", "codec_name": "ac3", "tags": {"language": "eng"}}]
    assert ma.donor_streams(orig, donor) == {1: (0, "ac3"), 2: (0, "ac3")}
    assert ma.donor_streams(orig, [{"codec_type": "video"}]) == {}
