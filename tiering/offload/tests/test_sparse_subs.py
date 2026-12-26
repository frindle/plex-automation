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


def swap_last_two(path):
    """the last two track entries of the file change places, each keeps its number"""
    with open(path, "r+b") as f:
        buf = f.read(1 << 16)
        ps = buf.rindex(st.TRACKS.to_bytes(4, "big")) + 4  # the first one is the seek head's
        n = 8 - buf[ps].bit_length() + 1
        size = int.from_bytes(buf[ps:ps + n], "big") - (1 << 7 * n)
        ps, pe = ps + n, ps + n + size
        ends = [z for e, _a, z in st.children(buf, ps, pe) if e == st.TRACKENTRY]
        f.seek(ends[-3])
        f.write(buf[ends[-2]:ends[-1]] + buf[ends[-3]:ends[-2]])


def test_the_donors_subtitle_track_is_the_chosen_one_when_its_track_entries_are_not_in_number_order(tmp_path, monkeypatch):
    orig, donor = files(tmp_path, monkeypatch, "volume=0.5", ac3=True)
    plain, ours = with_lines(donor, tmp_path), with_lines(orig, tmp_path)
    orig = str(tmp_path / "eng.mkv")
    _ff("-i", ours, "-map", "0", "-c", "copy", "-metadata:s:s:0", "language=eng", orig)
    french = tmp_path / "french.srt"
    french.write_text("1\n00:00:%02d,000 --> 00:00:%02d,000\nun\n\n" % (T0 + 1, T0 + 2))
    donor = str(tmp_path / "two.mkv")
    _ff("-i", plain, "-i", str(french), "-map", "0", "-map", "1", "-c", "copy", "-metadata:s:s:0", "language=eng",
        "-metadata:s:s:1", "language=fre", donor)
    swap_last_two(donor)
    subs = [t["number"] for t in st.MkvLayout(donor).tracks.values() if t["type"] == 17]
    assert len(subs) == 2 and subs[0] > subs[1]
    S, _log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is not None, rep.get("error") or rep
    n = next(t["number"] for t in S.orig.tracks.values() if t["type"] == 17)
    assert [x[2] for iv in S.aux_by for x in iv if x[0] == n] == [b"inside <i>one</i>"]


def test_our_own_sound_tracks_are_measured_as_themselves_when_their_entries_are_not_in_number_order(tmp_path, monkeypatch):
    orig, donor = files(tmp_path, monkeypatch, "volume=0.5", ac3=True)  # mono AC-3, then stereo TrueHD
    swap_last_two(orig)
    pairs, real = [], st.donor_level
    monkeypatch.setattr(st, "donor_level", lambda src, oi, repl, idx, ch, *a, **k: (pairs.append((oi, ch)), real(src, oi, repl, idx, ch, *a, **k))[1])
    S, _log, rep = plan(tmp_path, monkeypatch, orig, donor)
    assert S is not None, rep.get("error") or rep
    sound = [s for s in st.ffprobe_json(orig, "-show_streams")["streams"] if s["codec_type"] == "audio"]
    assert [s["codec_name"] for s in sound] == ["truehd", "ac3"]
    assert sorted(pairs) == [(i, s["channels"]) for i, s in enumerate(sound)] == [(0, 2), (1, 1)]
