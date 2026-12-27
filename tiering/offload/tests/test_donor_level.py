"""donor_filter / donor_gain_db: a stereo donor under a 5.1 original gets its centre filled, and every donor stretch is
brought to the original's level (lab 2965: -7.66 dB in a mono downmix). Audio only, short synthetic files."""
import os
import struct
import subprocess
import sys
import threading
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from test_avaudio import ac3f  # noqa: E402
from tiering.offload import avaudio as aa  # noqa: E402
from tiering.offload import mp4audio as ma  # noqa: E402
from tiering.offload import stitch as sx  # noqa: E402

PAN6 = "pan=5.1|FL=c0|FR=c1|FC=0.5*c0+0.5*c1"


def ff(*args):
    subprocess.run(["nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", "-y", "-threads", "1", *args], check=True)


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("lvl")
    noise = ["-f", "lavfi", "-i", "anoisesrc=d=30:r=48000:a=0.2:seed=1"]
    p = lambda n: str(d / n)  # noqa: E731
    ff(*noise, "-af", "pan=5.1|FL=c0|FR=c0|FC=c0|LFE=0*c0|BL=0*c0|BR=0*c0", "-c:a", "pcm_s16le", p("o.mka"))
    ff(*noise, "-af", "pan=stereo|FL=c0|FR=c0", "-c:a", "pcm_s16le", p("st.mka"))  # a stereo donor of the same sound
    ff("-i", p("o.mka"), "-af", "volume=-6dB", "-c:a", "pcm_s16le", p("quiet.mka"))
    ff("-f", "lavfi", "-i", "anullsrc=r=48000:cl=5.1", "-t", "30", "-c:a", "pcm_s16le", p("sil.mka"))
    ff("-f", "lavfi", "-i", "anoisesrc=d=30:r=48000:a=0.2:seed=2", "-af", "pan=7.1|" + "|".join(
        "%s=c0" % c for c in ("FL", "FR", "FC", "BL", "BR", "SL", "SR")) + "|LFE=0*c0", "-c:a", "pcm_s16le", p("o8.mka"))
    ff("-f", "lavfi", "-i", "anoisesrc=d=30:r=48000:a=0.1:seed=3", "-af", "pan=7.1|" + "|".join(
        "%s=c0" % c for c in ("FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR")), "-c:a", "pcm_s16le", p("n8.mka"))  # all eight alike
    return {k: p(k + ".mka") for k in ("o", "st", "quiet", "sil", "o8", "n8")}


def test_filter_branches():
    assert sx.donor_filter(6, 6, 0.0) is None
    assert sx.donor_filter(2, 2, 0.0) is None
    assert sx.donor_filter(2, 2, 0.0) is None and sx.donor_filter(3, 2, 0) is None  # no pan outside 2 -> 6/8
    assert sx.donor_filter(6, 2, 0.0) == PAN6
    assert sx.donor_filter(8, 2, 0.0) == "pan=7.1|FL=c0|FR=c1|FC=0.5*c0+0.5*c1"
    assert sx.donor_filter(6, 6, -3.0) == "volume=-3.00dB"  # a cut needs no limiter
    assert sx.donor_filter(6, 6, 7.6) == "volume=7.60dB,alimiter=limit=0.97:level=0:latency=1,asetpts=N/SR/TB"
    assert sx.donor_filter(6, 2, 2.0) == PAN6 + ",volume=2.00dB,alimiter=limit=0.97:level=0:latency=1,asetpts=N/SR/TB"


def test_gain_center_fill_matches_the_originals_downmix(clips):
    g = sx.donor_gain_db(clips["o"], 0, clips["st"], 0, 12.0, 20.0, 0.0, PAN6, 30.0)
    assert g == 0.0  # the filled centre makes its 5.1 the original's: nothing left to correct


def test_gain_same_file_is_zero(clips):
    assert sx.donor_gain_db(clips["o"], 0, clips["o"], 0, 12.0, 20.0, 0.0, None, 30.0) == 0.0


def test_gain_quiet_donor_is_boosted(clips):
    g = sx.donor_gain_db(clips["o"], 0, clips["quiet"], 0, 12.0, 20.0, 0.0, None, 30.0)
    assert 5.5 < g < 6.5
    assert -6.5 < sx.donor_gain_db(clips["quiet"], 0, clips["o"], 0, 12.0, 20.0, 0.0, None, 30.0) < -5.5


def test_gain_silence_and_failures_are_zero(clips):
    assert sx.donor_gain_db(clips["sil"], 0, clips["quiet"], 0, 12.0, 20.0, 0.0, None, 30.0) == 0.0
    assert sx.donor_gain_db(clips["o"], 0, clips["quiet"], 0, 2.0, 29.0, 0.0, None, 30.0) == 0.0  # no window of 2 s
    notes = []
    assert sx.donor_gain_db(clips["o"], 0, clips["quiet"], 5, 12.0, 20.0, 0.0, None, 30.0, notes) == 0.0  # no such stream
    assert notes and notes[0].startswith("level not matched")


def test_limiter_options_keep_level_and_timing(clips, tmp_path):
    """the alimiter in the filter does not lift the stretch (level=0) and does not delay it (latency=1)"""
    out = str(tmp_path / "x.mka")
    ff("-i", clips["quiet"], "-af", sx.donor_filter(6, 6, 6.0), "-c:a", "pcm_s16le", out)
    assert 5.5 < sx.donor_gain_db(out, 0, clips["quiet"], 0, 12.0, 20.0, 0.0, None, 30.0) < 6.5
    assert abs(float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", out],
                                    capture_output=True, text=True).stdout) - 30.0) < 0.05


def test_limiter_keeps_packet_times(clips, tmp_path):
    """alimiter's latency compensation bunches the times of its output (lab 2982 dtsx other: one packet too many in the gap);
    the filter's asetpts gives every packet the time of its samples, as an encode without the filter has"""
    def times(af):
        out = str(tmp_path / "t.mka")
        ff("-ss", "3.217", "-t", "5.3", "-i", clips["quiet"], *(["-af", af] if af else []), "-c:a", "ac3", out)
        return subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "packet=pts_time", "-of",
                               "csv=p=0", out], capture_output=True, text=True).stdout.split()
    plain = times(None)
    assert len(plain) > 100 and times(sx.donor_filter(6, 6, 6.0)) == plain


def test_donor_level_reports(clips):
    af, info = sx.donor_level(clips["o"], 0, clips["quiet"], 0, 6, 6, 12.0, 20.0, 0.0, 30.0)
    assert af.startswith("volume=") and "alimiter" in af and 5.5 < info["gain_db"] < 6.5 and info["upmix"] is None
    af, info = sx.donor_level(clips["o"], 0, clips["o"], 0, 6, 6, 12.0, 20.0, 0.0, 30.0)
    assert af is None and info["gain_db"] == 0.0 and info["upmix"] is None and info["took_s"] >= 0


def test_downmixing_encode_is_measured_through_its_downmix(clips, tmp_path):
    """a 7.1 donor under a 7.1 track whose encode makes 5.1 (DTS core): the -ac 6 downmix is quieter; the gain brings the
    rebuilt 5.1 back to the original's level (lab 2979 dtsx other: -2.3 dB)"""
    af, info = sx.donor_level(clips["o8"], 0, clips["o8"], 0, 6, 8, 12.0, 20.0, 0.0, 30.0, int_enc=True)
    assert af and info["gain_db"] > 1.0 and info["upmix"] is None
    out = str(tmp_path / "r6.mka")
    ff("-i", clips["o8"], "-af", af, "-ac", "6", "-c:a", "pcm_s16le", out)
    assert sx.donor_gain_db(clips["o8"], 0, out, 0, 12.0, 20.0, 0.0, None, 30.0) == 0.0  # within the 1 dB dead band
    assert sx.donor_level(clips["o8"], 0, clips["o8"], 0, 8, 8, 12.0, 20.0, 0.0, 30.0)[0] is None  # same layout: nothing


def test_integer_encode_of_a_float_donor_is_measured_as_it_is_downmixed(clips, tmp_path):
    """a 5.1 donor whose decoder gives float (AC-3, E-AC-3, AAC) under a stereo track with integer sound: the measure left the
    sample format open and downmixed in float, the encode scaled its integer downmix down, 7.7 dB quieter (lab open)"""
    don = str(tmp_path / "f6.mka")
    ff("-i", clips["o"], "-c:a", "pcm_f32le", don)
    af, info = sx.donor_level(clips["st"], 0, don, 0, 2, 6, 12.0, 20.0, 0.0, 30.0, int_enc=True)
    assert af.startswith("aformat=sample_fmts=s32:channel_layouts=stereo,volume=") and info["gain_db"] > 1.0
    out = str(tmp_path / "r2.wav")
    for enc in (["-af", af, "-ac", "2"],  # PCM, A-law, ADPCM; then the framed MP2 graph, which downmixes in float
                ["-filter_complex", "[0:a:0]%s,aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[o]" % af, "-map", "[o]"]):
        ff("-i", don, *enc, "-c:a", "pcm_s16le", out)
        assert sx.donor_gain_db(clips["st"], 0, out, 0, 12.0, 20.0, 0.0, None, 30.0) == 0.0  # within the 1 dB dead band
        peak = subprocess.run(["ffmpeg", "-nostdin", "-i", out, "-af", "volumedetect", "-f", "null", "-"], capture_output=True,
                              text=True).stderr.split("max_volume:")[1].split()[0]
        assert float(peak) < -0.2  # under the limiter's 0.97: nothing clipped
    # a float encode takes the float downmix: this donor's own format
    af = sx.donor_level(clips["st"], 0, don, 0, 2, 6, 12.0, 20.0, 0.0, 30.0)[0]
    assert af.startswith("aformat=sample_fmts=fltp:channel_layouts=stereo")


@pytest.mark.parametrize("enc", ["libmp3lame", "libopus", "fdkaac"])
def test_an_encode_that_keeps_integers_gets_the_float_downmix_that_was_measured(clips, tmp_path, enc):
    """an MP3, Opus or HE-AAC encode of a PCM or FLAC 5.1 donor keeps its integers, so with no gain to apply (the volume filter
    makes them float) the encode's own downmix was the scaled one: 7.7 dB under the float downmix that was measured"""
    ref, out = str(tmp_path / "ref.mka"), str(tmp_path / "out.mka")
    ff("-i", clips["o"], "-af", "aformat=sample_fmts=fltp:channel_layouts=stereo", "-c:a", "pcm_f32le", ref)
    af, info = sx.donor_level(ref, 0, clips["o"], 0, 2, 6, 12.0, 20.0, 0.0, 30.0)
    assert info["gain_db"] == 0.0
    if enc == "fdkaac":
        subprocess.run(sx.fdk_wav_cmd(clips["o"], 0, 0.0, 30.0, {"ch": 2, "rate": 24000, "orate": 48000}, out, af), check=True)
    else:
        ff("-i", clips["o"], *(["-af", af] if af else []), "-ac", "2", "-ar", "48000", "-c:a", enc, "-b:a", "192k", out)
    assert sx.donor_gain_db(ref, 0, out, 0, 12.0, 20.0, 0.0, None, 30.0) == 0.0


# ---- the filter reaches each container's ffmpeg

def test_mkv_fdk_wav_cmd_puts_the_filter_first():
    t = {"ch": 6, "codec": "A_AAC", "rate": 48000, "private": b"\x13\x90"}
    base = sx.fdk_wav_cmd("d.mkv", 0, 1.0, 2.0, t, "w.wav")
    cmd = sx.fdk_wav_cmd("d.mkv", 0, 1.0, 2.0, t, "w.wav", PAN6)
    assert cmd[cmd.index("-af") + 1] == PAN6 + "," + base[base.index("-af") + 1]
    assert [x for x in cmd if x != PAN6 + "," + base[base.index("-af") + 1]] == [x for x in base if x != base[base.index("-af") + 1]]


def test_mp4_encode_runs_the_filter_before_the_resample(monkeypatch):
    seen = []
    monkeypatch.setattr(ma, "_ff", lambda args, tool="ffmpeg": seen.append(args))
    monkeypatch.setattr(ma, "read_packets", lambda p, i: [(0, b"a"), (0, b"b")])
    info = {"rate": 48000, "spf": 1024, "ch": 6}
    for af in (None, PAN6):
        assert ma.encode("aac", info, ["-i", "d"], 1, 64000, *([af] if af else [])) == [b"b"]
    assert seen[0][seen[0].index("-af") + 1] == "aresample=48000"
    assert seen[1][seen[1].index("-af") + 1] == PAN6 + ",aresample=48000"
    assert [x for x in seen[1] if not x.endswith("aresample=48000") and "a.mka" not in x] == [x for x in seen[0] if x != "aresample=48000" and "a.mka" not in x]


def test_avi_encodes_run_the_filter_on_the_donor_only(monkeypatch):
    seen = []
    first = ac3f(0, 28)[:16]
    fr = b"".join(ac3f(0, 28) for _ in range(40))
    monkeypatch.setattr(aa, "_ff", lambda args, secs=300: seen.append(args) or fr)
    for af in (None, PAN6):
        aa.encode_framed("ac3", "donor", 0, 10.0, [1536] * 30, first, 6, af)
    fg = [a[a.index("-filter_complex") + 1] for a in seen]
    assert fg[0].startswith("[0:a:0]aresample=48000,aformat=")
    assert fg[1] == "[0:a:0]" + PAN6 + "," + fg[0][7:]
    seen.clear()
    wfx = struct.pack("<HHIIHH", 1, 2, 8000, 32000, 4, 16)
    monkeypatch.setattr(aa, "_ff", lambda args, secs=300, inp=None: seen.append(args) or aa._wav(wfx, bytes(40000)))
    for af in (None, "volume=3.00dB"):
        aa.encode_fixed("pcm_s16", "donor", 0, 1.0, 400, wfx, af=af)
    assert "-af" not in seen[0] and seen[1][seen[1].index("-af") + 1] == "volume=3.00dB"
    assert [x for x in seen[1] if x not in ("-af", "volume=3.00dB")] == seen[0]


def test_float_encode_is_measured_through_a_float_downmix(clips, tmp_path):
    """an AC-3/E-AC-3 encode takes float samples: its -ac 6 downmix of a 7.1 donor is not scaled down as the integer one is, so
    the gain measured on the integer read made the stretch 4.7 dB too loud (lab c3)"""
    af, info = sx.donor_level(clips["o8"], 0, clips["o8"], 0, 6, 8, 12.0, 20.0, 0.0, 30.0)
    out = str(tmp_path / "r6.mka")
    ff("-i", clips["o8"], "-af", af or "anull", "-ac", "6", "-c:a", "pcm_f32le", out)
    assert abs(sx.donor_gain_db(clips["o8"], 0, out, 0, 12.0, 20.0, 0.0, "aformat=channel_layouts=5.1", 30.0)) < 1.0


def test_flac_encode_keeps_the_tracks_bit_depth():
    """the stretch's FLAC frames must have the track's bit depth: 16-bit frames in a 24-bit track stop the decoder (lab flac)"""
    si = bytes([0x80, 0, 0, 34]) + b"\x10\x00\x10\x00" + b"\0" * 6 + bytes([0x0B, 0xB8, 0x01 | 0x20 | 0x04, 0x70])
    assert sx.flac_bits({"private": b"fLaC" + si}) == 24 and sx.flac_bits({"private": None}) == 16
    assert sx.flac_bits({"bits": 16, "private": b"fLaC" + si}) == 16
    t = {"codec": "A_FLAC", "ch": 2, "rate": 48000, "private": b"fLaC" + si}
    assert sx.enc_opts(t)[0][:4] == ["-sample_fmt", "s32", "-bits_per_raw_sample", "24"]  # -strict -2 would write 32-bit frames
    # a frame longer than the STREAMINFO's largest block stops the decoder: the encoder's 4608 at 48 kHz against 4096
    assert sx.flac_block(t) == 4096 and sx.enc_opts(t)[0][-2:] == ["-frame_size", "4096"]
    assert sx.flac_block({"private": None}) == 0 and "-frame_size" not in sx.enc_opts(dict(t, private=None, bits=16))[0]
    assert sx.enc_opts(dict(t, private=None, bits=16))[0] == ["-sample_fmt", "s16"]


def test_float_encoders_are_found_by_encoder_not_by_codec_id():
    """a legacy A_AAC/MPEG4/LC id still has the float AAC encoder; DTS, FLAC and PCM take integers"""
    assert not sx.int_enc({"codec": "A_AAC/MPEG4/LC"}) and not sx.int_enc({"codec": "A_VORBIS"})
    assert sx.int_enc({"codec": "A_DTS"}) and sx.int_enc({"codec": "A_FLAC"}) and sx.int_enc({"codec": "A_PCM/INT/LIT", "bits": 16})


def rms_db(path, af):
    """the overall RMS of all channels of the file after the filter, in dB"""
    r = subprocess.run(["ffmpeg", "-nostdin", "-i", path, "-af", af + ",astats=measure_perchannel=none", "-f", "null", "-"],
                       capture_output=True, text=True).stderr
    return float(r.split("Overall")[1].split("RMS level dB:")[1].split()[0])


@pytest.mark.parametrize("int_enc", [True, False], ids=["dts", "eac3"])
@pytest.mark.parametrize("donor", ["same", "5.1"])
def test_a_7_1_original_under_a_5_1_encode_is_measured_through_its_own_5_1(clips, tmp_path, int_enc, donor):
    """the original's 8-channel mono mix is scaled differently from the 6-channel one the encode's sound gets: the rebuilt 5.1
    played 2.2 dB under the original's own (a DTS core or E-AC-3 independent substream of a 7.1 track), from a donor of the
    same track or a 5.1 made from it"""
    fold = "aformat=sample_fmts=fltp:channel_layouts=5.1"
    don = clips["n8"]
    if donor == "5.1":
        don = str(tmp_path / "d6.mka")
        ff("-i", clips["n8"], "-af", fold, "-c:a", "pcm_s16le", don)
    af, info = sx.donor_level(clips["n8"], 0, don, 0, 6, 6 if donor == "5.1" else 8, 12.0, 20.0, 0.0, 30.0, int_enc=int_enc, oc=8)
    out = str(tmp_path / "r.wav")
    ff("-i", don, *(["-af", af] if af else []), "-ac", "6", "-c:a", "pcm_f32le", out)
    assert abs(rms_db(out, "anull") - rms_db(clips["n8"], fold)) < 0.3


def test_an_original_with_the_encodes_channels_is_measured_as_before(clips):
    assert sx.donor_level(clips["o"], 0, clips["o"], 0, 6, 6, 12.0, 20.0, 0.0, 30.0, oc=6)[0] is None
    af, info = sx.donor_level(clips["o8"], 0, clips["o8"], 0, 6, 8, 12.0, 20.0, 0.0, 30.0, int_enc=True)
    assert info["gain_db"] > 1.0  # no oc: the old 8-channel read


@pytest.mark.parametrize("dep, want", [(True, 8), (False, 0)])
def test_an_mp4_track_with_a_dependent_substream_tells_donor_level_the_original_is_7_1(monkeypatch, dep, want):
    seen = {}
    monkeypatch.setattr(ma.sx, "ffprobe_json", lambda *a, **k: {"streams": [{"channels": 6}]})
    monkeypatch.setattr(ma.sx, "donor_level", lambda *a, **k: seen.update(k) or (None, None))
    S = SimpleNamespace(src="o", repl="d", cA=1.0, cB=2.0, voff_a=0.0)
    ma._level(S, {"ordinal": 0, "ch": 6, "key": "eac3", "dep": dep}, 0, {})
    assert seen["oc"] == want


@pytest.mark.parametrize("dep", [True, False])
def test_an_mp4_7_1_track_is_measured_through_its_5_1_fold_and_a_5_1_one_marked_dependent_keeps_its_level(clips, dep):
    S = SimpleNamespace(src=clips["n8"], repl=clips["n8"], cA=12.0, cB=20.0, voff_a=0.0, odur=30.0)
    rep = {}
    ma._level(S, {"ordinal": 0, "ch": 6, "key": "eac3", "dep": dep}, 0, rep)
    assert (abs(rep["level"]["gain_db"]) < 0.3) is dep  # the fold reads the original as the encode's sound is
    S = SimpleNamespace(src=clips["o"], repl=clips["quiet"], cA=12.0, cB=20.0, voff_a=0.0, odur=30.0)
    rep = {}
    ma._level(S, {"ordinal": 0, "ch": 6, "key": "eac3", "dep": dep}, 0, rep)
    assert abs(rep["level"]["gain_db"] - 6.0) < 0.3  # a 5.1 original folded to 5.1 stays as measured


def test_a_matroska_plan_tells_donor_level_the_originals_channels(monkeypatch, tmp_path):
    """the plan's own donor_af (the closure the audio encodes call), run to the first audio encode on a stand-in layout"""
    class Seen(Exception):
        pass

    def stop(*a, **k):
        seen.update(k)
        raise Seen
    seen = {}
    vt = {"number": 1, "type": 1, "codec": "V_MPEG4/ISO/AVC", "w": 1920, "h": 1080, "private": b"", "dd": 0, "lang": "und"}
    at = {"number": 2, "type": 2, "codec": "A_EAC3", "ch": 8, "rate": 48000, "lang": "eng", "private": b""}
    lay = SimpleNamespace(scale=sx.NS, tracks={1: vt, 2: at}, vcues=lambda: [(0, 100), (2 * sx.NS, 900)], duration=0, end=1000, first_cluster=0,
                          clusters=lambda *a, **k: iter([]))
    streams = [{"codec_type": "video", "codec_name": "h264"}, {"codec_type": "audio", "codec_name": "eac3", "channels": 8, "tags": {"language": "eng"}}]
    for k, v in dict(open_layout=lambda p: lay, live_ramp=lambda *a: None, find_offset=lambda *a, **k: 0.0, ffprobe_json=lambda *a, **k: {"streams": streams},
                     gap_stats=lambda *a: ({}, 0), aux_layout=lambda *a: {2: (0, 2 * sx.NS, [0])}, MkvLayout=lambda p: (_ for _ in ()).throw(sx.Unsupported()),
                     video_align=lambda *a, **k: (0.0, 1.0), donor_fit=lambda *a: {}, _mkv_start=lambda m: 0.0, kept_subs=lambda *a: ({}, {}),
                     ended_audio=lambda *a: set(), hdr_meta=lambda p: {}, stretch_ps=lambda m, v, *a: v, parse_cp=lambda c, p: {"nal_len": 4, "nals": []},
                     junction_at_b=lambda *a: ([], [], None, None), mean_period=lambda *a: 0, std_fps=lambda p: sx.Fraction(24),
                     donor_level=stop).items():
        monkeypatch.setattr(sx, k, v)
    a = SimpleNamespace(orig="o", repl="r", at=100, to=900, lost=False, synth_lost=False, synth_shift=None, video_encoder="h264_nvenc")
    with sx.ThreadPoolExecutor(1) as ex, pytest.raises(Seen):
        sx._plan(a, {}, str(tmp_path), ex.submit, [])
    assert (seen["oc"], seen["int_enc"]) == (8, False)


def test_the_plan_runs_the_packet_hashes_beside_the_video_alignment(monkeypatch, tmp_path):
    """video_align and both windows of packet hashes are out at once (a barrier of three), and a refusal in one still ends the plan"""
    class Seen(Exception):
        pass

    def stop(*a, **k):
        seen.update(k)
        raise Seen
    seen = {}
    gate = threading.Barrier(3)
    fails = []

    def meet(*a, **k):
        gate.wait(5)  # BrokenBarrierError when the three are not out together
        if fails:
            raise sx.Refuse("no")
        return 0.0, 1.0
    monkeypatch.setattr(sx, "window_packets", lambda m, lo, hi, want=None, hashed=False: meet() and {})
    vt = {"number": 1, "type": 1, "codec": "V_MPEG4/ISO/AVC", "w": 1920, "h": 1080, "private": b"", "dd": 0, "lang": "und"}
    at = {"number": 2, "type": 2, "codec": "A_EAC3", "ch": 8, "rate": 48000, "lang": "eng", "private": b""}
    lay = SimpleNamespace(scale=sx.NS, tracks={1: vt, 2: at}, vcues=lambda: [(0, 100), (2 * sx.NS, 900)], duration=0, end=1000, first_cluster=0,
                          clusters=lambda *a, **k: iter([]))
    streams = [{"codec_type": "video", "codec_name": "h264"}, {"codec_type": "audio", "codec_name": "eac3", "channels": 8, "tags": {"language": "eng"}}]
    for k, v in dict(open_layout=lambda p: lay, live_ramp=lambda *a: None, find_offset=lambda *a, **k: 0.0, ffprobe_json=lambda *a, **k: {"streams": streams},
                     gap_stats=lambda *a: ({}, 0), aux_layout=lambda *a: {2: (0, 2 * sx.NS, [0])}, MkvLayout=lambda p: lay,
                     video_align=meet, donor_fit=lambda *a: {}, _mkv_start=lambda m: 0.0, kept_subs=lambda *a: ({}, {}),
                     ended_audio=lambda *a: set(), hdr_meta=lambda p: {}, stretch_ps=lambda m, v, *a: v, parse_cp=lambda c, p: {"nal_len": 4, "nals": []},
                     junction_at_b=lambda *a: ([], [], None, None), mean_period=lambda *a: 0, std_fps=lambda p: sx.Fraction(24),
                     donor_level=stop).items():
        monkeypatch.setattr(sx, k, v)
    a = SimpleNamespace(orig="o", repl="r", at=100, to=900, lost=False, synth_lost=False, synth_shift=None, video_encoder="h264_nvenc")
    with sx.ThreadPoolExecutor(1) as ex, pytest.raises(Seen):
        sx._plan(a, {}, str(tmp_path), ex.submit, [])
    fails.append(1)
    gate.reset()
    with sx.ThreadPoolExecutor(1) as ex, pytest.raises(sx.Refuse):
        sx._plan(a, {}, str(tmp_path), ex.submit, [])
