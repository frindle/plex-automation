"""What clipshim counts as a CPU video encode: the rule the rest of the suite runs under."""
import os

import pytest

import clipshim as c


def enc(*a):
    return c.encodes(["ffmpeg", *a])


def test_a_named_cpu_encoder_is_an_encode():
    assert enc("-y", "-i", "a.mkv", "-c:v", "libx265", "o.mp4")
    assert enc("-f", "lavfi", "-i", "testsrc2", "-vcodec", "mpeg4", "o.avi")
    assert enc("-i", "a", "-codec:v", "ffv1", "o.mkv")
    assert enc("-i", "a", "-c", "libx264", "o.mkv")
    assert enc("-i", "a", "-c:v:0", "libsvtav1", "-f", "null", "-")


def test_a_video_output_with_no_codec_is_an_encode():
    assert enc("-i", "a.mkv", "o.mp4")
    assert enc("-i", "a.mkv", "-c:a", "aac", "-f", "matroska", "-")


def test_copy_decode_and_hardware_are_not():
    assert not enc("-i", "a.mkv", "-c", "copy", "o.mp4")
    assert not enc("-i", "a.mkv", "-c:v", "copy", "-c:a", "aac", "o.mp4")
    assert not enc("-i", "a.mkv", "-f", "null", "-")
    assert not enc("-c:v", "libdav1d", "-i", "a.mkv", "-f", "framemd5", "-")  # a decoder named before the input
    assert not enc("-i", "a", "-pix_fmt", "yuv420p", "-f", "yuv4mpegpipe", "-")
    assert not enc("-i", "a.mkv", "-vn", "o.wav")
    assert not enc("-i", "a.mkv", "-frames:v", "1", "o.png")
    assert not enc("-i", "a.mkv", "-c:v", "hevc_nvenc", "-f", "null", "-")
    assert not enc("-hide_banner", "-encoders")


def test_backstop_names_any_cpu_codec_option_wherever_it_sits():
    f = lambda *a: c.cpu_encoder_named(["ffmpeg", *a])  # noqa: E731
    assert f("-i", "a", "-c:v:1", "libx264", "-c:v:0", "copy", "o.mkv") == "libx264"  # the last spec wins in ffmpeg, not here
    assert f("-i", "a", "-c:v:0", "copy", "-c:v:1", "libx265", "o.mkv") == "libx265"
    assert f("-i", "a", "-newflag", "-c:v", "libsvtav1", "o.mkv") == "libsvtav1"  # an unlisted no-arg flag shifts parse_ffmpeg
    assert f("-i", "a", "-c:0", "libx264", "o.mkv") == "libx264"
    assert f("-i", "a", "-codec:v", "LIBX264", "o.mkv") == "libx264"
    assert f("-i", "a", "-vcodec", "mpeg4", "o.avi") == "mpeg4"
    assert f("-i", "a", "-c", "ffv1", "o.mkv") == "ffv1"
    assert f("-i", "a", "-c:v", "libx264", "o1.mkv", "-i", "b", "-f", "null", "-") == "libx264"
    assert f("-i", "a", "-c:v", "mpeg4", "o1.avi", "-i", "b", "-f", "null", "-") == "mpeg4"


def test_backstop_lets_copy_rawvideo_and_decoders_through():
    f = lambda *a: c.cpu_encoder_named(["ffmpeg", *a])  # noqa: E731
    assert f("-i", "a", "-c", "copy", "o.mkv") is None
    assert f("-i", "a", "-c:v", "rawvideo", "-f", "rawvideo", "-") is None
    assert f("-c:v", "mpeg4", "-i", "a.avi", "-f", "framemd5", "-") is None  # a decoder named before its input
    assert f("-c:v", "libdav1d", "-i", "a.mkv", "-f", "null", "-") is None
    assert f("-xerror", "-c:v", "libaom-av1", "-i", "a.ivf", "-f", "framemd5", "-") is None


def run_shim(tool, *a, env=None):
    import subprocess
    import sys
    import os
    return subprocess.run([sys.executable, c.__file__, tool, *a], capture_output=True, text=True,
                          env={**os.environ, "TIERING_CLIP_DIR": "/nonexistent", "TIERING_CLIP_LOG": "", "TIERING_CLIP_RECORD": "", **(env or {})})


def test_backstop_exits_98_before_the_real_ffmpeg(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(c, "real_tool", lambda t: ran.append(t) or "/bin/false")
    for argv in (["ffmpeg", "-i", "a.mkv", "-newflag", "-c:v:1", "libx264", "-c:v:0", "copy", str(tmp_path / "o.mkv")],
                 ["ffmpeg", "-i", "a.mkv", "-vn", "-c:v", "libx265", "o.wav"]):  # whatever the classifier made of them
        with pytest.raises(SystemExit) as e:
            c.passthrough(argv)
        assert e.value.code == 98
    assert not ran


def test_backstop_refuses_a_video_output_that_would_get_ffmpegs_default_cpu_encoder(monkeypatch):
    monkeypatch.setattr(c, "real_tool", lambda t: "/bin/false")
    d = lambda *a: c.default_encode(["ffmpeg", *a])  # noqa: E731
    assert d("-i", "a.y4m", "-newflag", "o.mkv")  # misparsed by parse_ffmpeg, still caught
    assert d("-i", "a.mkv", "-c:a", "copy", "o.mp4")
    assert not d("-i", "a.mkv", "-c", "copy", "o.mkv")
    assert not d("-i", "a.mkv", "-c:v", "hevc_qsv", "o.mkv")
    assert not d("-i", "a.mkv", "-vn", "o.mka") and not d("-i", "a.mkv", "-vn", "o.mp4")
    assert not d("-i", "a.mkv", "-f", "null", "-") and not d("-i", "a.mkv", "o.png")
    with pytest.raises(SystemExit) as e:
        c.passthrough(["ffmpeg", "-i", "a.y4m", "-newflag", "o.mkv"])
    assert e.value.code == 98


def test_encoder_launchers_never_pass_through_on_a_miss(tmp_path):
    for tool in ("x265", "x264", "vopenc"):
        r = run_shim(tool, "-o", str(tmp_path / "o.bin"), "-")
        assert r.returncode == c.MISS_RC == 97
    with pytest.raises(SystemExit) as e:
        c.passthrough(["x265", "-o", "o.bin", "-"])
    assert e.value.code == 97


def test_an_input_anywhere_but_dev_proc_sys_is_keyed_by_its_content(monkeypatch):
    monkeypatch.setattr(c.os.path, "isfile", lambda p: True)
    monkeypatch.setattr(c, "sha_file", lambda p: "H")
    for d in ("/opt/runner", "/usr/share", "/etc", "/lib64", "/bin", "/tmp"):
        norm, _ = c.normalize(["ffmpeg", "-i", d + "/in.mkv", "o.mkv"], [])
        assert norm[2] == "{IN:H}.mkv", d
    for d in ("/dev/shm", "/proc/self", "/sys/x"):
        assert c.normalize(["ffmpeg", "-i", d + "/in.mkv", "o.mkv"], [])[0][2] == d + "/in.mkv"


def test_a_preset_shim_dir_does_not_turn_the_shim_off_without_control(tmp_path, monkeypatch):
    preset = tmp_path / "preset"
    preset.mkdir()
    monkeypatch.setenv("TIERING_CLIP_SHIM_DIR", str(preset))
    monkeypatch.delenv("TIERING_CLIP_INSTALLED", raising=False)
    monkeypatch.delenv("TIERING_CLIP_CONTROL", raising=False)
    monkeypatch.setenv("PATH", os.environ["PATH"])  # restored on exit
    c.install()
    d = os.environ["TIERING_CLIP_SHIM_DIR"]
    assert d != str(preset) and os.environ["PATH"].startswith(d) and os.environ["TIERING_CLIP_INSTALLED"] == d
    c.install()  # a worker with the inherited dir keeps it
    assert os.environ["TIERING_CLIP_SHIM_DIR"] == d


def test_a_preset_shim_dir_is_honoured_with_control(tmp_path, monkeypatch):
    preset = tmp_path / "preset"
    preset.mkdir()
    monkeypatch.setenv("TIERING_CLIP_SHIM_DIR", str(preset))
    monkeypatch.setenv("TIERING_CLIP_CONTROL", "1")
    monkeypatch.delenv("TIERING_CLIP_INSTALLED", raising=False)
    c.install()
    assert os.environ["TIERING_CLIP_SHIM_DIR"] == str(preset)


def test_the_x265_pool_size_is_not_part_of_the_key():
    a, _ = c.normalize(["x265", "--pools", "11", "--frame-threads", "4", "-o", "o.hevc"], ["o.hevc"])
    b, _ = c.normalize(["x265", "--pools", "4", "--frame-threads", "4", "-o", "o.hevc"], ["o.hevc"])
    assert a == b and "11" not in a
    f, _ = c.normalize(["ffmpeg", "-x265-params", "open-gop=0:pools=11:frame-threads=4", "o.mkv"], [])
    g, _ = c.normalize(["ffmpeg", "-x265-params", "open-gop=0:pools=2:frame-threads=4", "o.mkv"], [])
    assert f == g and f[2] == "open-gop=0:pools=N:frame-threads=4"
