"""What clipshim counts as a CPU video encode: the rule the rest of the suite runs under."""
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
