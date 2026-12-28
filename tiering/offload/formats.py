"""The format table: one entry per file class that may be offloaded by itself (classgate.py).
A new format is a new FORMATS line, nothing else. The class string is
container-codec-bits-hdr-dv-field-captions-videotracks-res, as classgate.facts() builds it.
A class listed here is still offloaded only while the promote jobs' allowed file also lists it
and carries this code's gate tag (classgate), so the table alone never starts an offload.
The test chain generator reads the same table: per class it needs the class string, the audio
set the class may carry, and the container (the first field)."""

# class -> audio (codec, profile) pairs admitted for that class on top of AUDIO_OK
FORMATS = {
    "mkv-hevc-10b-sdr-none-prog-nocc-v1-hd": [],  # deploy 57/61 pack: six tests passed
}

# audio whose rebuild from another release is proven; Atmos E-AC-3, TrueHD, DTS-HD are not in it
AUDIO_OK = {("ac3", None), ("aac", "LC"), ("dts", "DTS"), ("opus", None), ("mp3", None), ("eac3", None)}
PROFILED = ("aac", "dts", "eac3")  # codecs whose profile counts


def audio_why(audio, extra=()):
    """audio: [[codec, profile], ...] as classgate stores it. None when every track is proven."""
    ok = AUDIO_OK | {tuple(x) for x in extra}
    bad = sorted({f"{c}/{p}" for c, p in audio if (c, p if c in PROFILED else None) not in ok})
    return f"audio not proven: {','.join(bad)}" if bad else None
