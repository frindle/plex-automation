"""File classes and sounds whose rebuild from another release is proven (classgate.py offloads them).
A class string is container-codec-bits-hdr-dv-field-captions-videotracks-res, as classgate.facts() builds it.
A new format needs no line here: the promote job adds its class to the allowed file once all six tests passed.
Never add an untested class: PROVEN is admitted as soon as the allowed file carries this code's gate tag."""

# class -> audio (codec, profile) pairs admitted for that class on top of AUDIO_OK
PROVEN = {
    "mkv-hevc-10b-sdr-none-prog-nocc-v1-hd": [],  # deploy 57/61 pack: six tests passed
}

# audio whose rebuild from another release is proven; Atmos E-AC-3, TrueHD, DTS-HD are not in it
AUDIO_OK = {("ac3", None), ("aac", "LC"), ("dts", "DTS"), ("opus", None), ("mp3", None), ("eac3", None)}
PROFILED = ("aac", "dts", "eac3", "truehd")  # codecs whose profile counts; for TrueHD its channel count ("8ch"): 7.1 and 5.1 are encoded differently


def audio_why(audio, extra=(), only=None):
    """audio: [[codec, profile], ...] as classgate stores it. None when every track is proven.
    only: the sounds a class was tested with when no file of it has every proven sound: nothing else passes in it."""
    ok = AUDIO_OK | {tuple(x) for x in extra}
    if only is not None:
        ok &= {tuple(x) for x in only if isinstance(x, list)}
    bad = sorted({f"{c}/{p}" for c, p in audio if (c, p if c in PROFILED else None) not in ok})
    return f"audio not proven: {','.join(bad)}" if bad else None
