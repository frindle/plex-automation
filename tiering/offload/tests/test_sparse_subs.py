"""The text subtitles of a gap come from the donor's own packets there: ffmpeg, asked for a subtitle track alone, reads on to the
track's next line, which with few lines is the rest of the film. Real plan() of the made-up AV1 original of test_truehd_plan."""
import pytest

from tiering.offload import stitch as st
from tiering.offload.tests.test_av1stitch import LEN, T0, _ff, av1_ffmpeg  # noqa: F401
from tiering.offload.tests.test_truehd_plan import files, plan

LINES = ((2, 3, "before"), (T0 - 1, T0 + 1, "crosses the start"), (T0 + 1, T0 + 2, "inside <i>one</i>"), (T0 + LEN + 1.5, T0 + LEN + 2, "after"))


def with_lines(path, tmp_path, late=0.0):
    """path with a text subtitle track of LINES, `late` seconds later"""
    ms = lambda s: "00:00:%02d,%03d" % divmod(round((s + late) * 1000), 1000)  # noqa: E731
    srt = tmp_path / "lines.srt"
    srt.write_text("".join("%d\n%s --> %s\n%s\n\n" % (i, ms(a), ms(b), x) for i, (a, b, x) in enumerate(LINES, 1)))
    out = path[:-4] + ".subs.mkv"
    _ff("-i", path, "-i", str(srt), "-map", "0", "-map", "1", "-c", "copy", "-c:s", "srt", out)
    return out


@pytest.mark.parametrize("late", [0.0, 1.0])  # the donor's film runs a second later than ours
def test_subtitle_lines_of_a_gap_are_read_from_the_donors_packets_without_ffmpeg(tmp_path, monkeypatch, late):
    orig, donor = files(tmp_path, monkeypatch, "volume=0.5", ac3=True, delay=late)
    orig, donor = with_lines(orig, tmp_path), with_lines(donor, tmp_path, late)
    ran, run = [], st.audio_run
    monkeypatch.setattr(st, "audio_run", lambda cmd, *a, **k: (ran.append(cmd), run(cmd, *a, **k))[1])
    S, _log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is not None, rep.get("error") or rep
    n = next(t["number"] for t in S.orig.tracks.values() if t["type"] == 17)
    assert S.strat[n]["strategy"] == "encode"
    got = [(x[1] * S.orig.scale / 1e9, x[2], x[3]) for iv in S.aux_by for x in iv if x[0] == n]
    assert [x[1] for x in got] == [b"inside <i>one</i>"]
    assert abs(got[0][0] - (T0 + 1)) < 0.03
    assert not [c for c in ran if any("0:s:" in str(x) for x in c)]
