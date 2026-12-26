"""find_offset on an original with no sound near the gap (a track that ends early, silence): other places with
sound, else the picture; a healthy file keeps today's path and reads. Fakes only: no decode."""
import math
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from tiering.offload import stitch as st  # noqa: E402

FPS, D = 24, 7.0           # frame rate; the replacement's time - the original's
CA, CB, SOUND_END = 1200.0, 1260.0, 28.6


_PX = [(rnd.uniform(1.5, 14), rnd.uniform(0, 6.3), rnd.uniform(0.2, 3), rnd.uniform(0, 6.3))
       for rnd in (random.Random(i) for i in range(576))]


def pic(t, period=None):
    """a 32x18 grey picture that is different at every moment (two sinusoids of their own speed per pixel); a period repeats it"""
    if period:
        t = t % period
    return bytes(int(128 + 70 * math.sin(a * t + b) + 40 * math.sin(c * t + d)) for a, b, c, d in _PX)


class World:
    """an original and a replacement of the same film D s apart; knobs break one thing each"""
    def __init__(self, monkeypatch, sound_end=SOUND_END, period=None, flat=False, donor_after=D, key_every=2.0, unrelated=False, bad_after=False):
        self.calls, self.period, self.flat, self.donor_after = [], period, flat, donor_after
        self.key_every, self.unrelated, self.sound_end, self.bad_after = key_every, unrelated, sound_end, bad_after
        monkeypatch.setattr(st, "grey_frames", self.grey_frames)
        monkeypatch.setattr(st, "envelope", self.envelope)
        monkeypatch.setattr(st, "sound_times", self.sound_times)

    def frame(self, path, t):
        if self.flat and path == "o":
            return bytes([30] * 576)
        if path == "r":
            t -= self.donor_after if t - D >= CB else D
            if self.unrelated or (self.bad_after and t + D >= CB):
                t += 1234.5
        return pic(t, self.period)

    def grey_frames(self, path, start, dur, vf="", vi=0, keys=False):
        self.calls.append(("grey", path, round(start, 2), round(dur, 2), keys))
        step = self.key_every if keys and path == "r" else 1 / FPS
        k = math.ceil(start / step - 1e-9)
        out = []
        while k * step < start + dur - 1e-9:
            out.append((k * step, self.frame(path, k * step)))
            k += 1
        return out

    def sig(self, t):
        return abs(math.sin(t * 7.3) * math.sin(t * 0.37) + math.sin(t * 91.0)) + (t // 0.5 % 5) * 0.3

    def envelope(self, path, start, dur, track=0, rate=1000):
        self.calls.append(("env", path, round(start, 2), round(dur, 2)))
        lag = D if path == "r" else 0.0
        end = self.sound_end if path == "o" else 1e9  # the original's track stops there: later windows decode to nothing
        return [self.sig(start + i / rate - lag) for i in range(int(dur * rate)) if start + i / rate < end]

    def sound_times(self, path, lo, dur):
        self.calls.append(("probe", path, round(lo, 2), round(dur, 2)))
        return [t / 50 for t in range(int(lo * 50), int((lo + dur) * 50)) if t / 50 < self.sound_end]


def test_original_whose_sound_ends_early_is_lined_up_by_picture(monkeypatch):
    # the live case: one audio track that ends 28.6 s into the file, the gap at 20 min; find_offset raised ToolError
    w = World(monkeypatch)
    rep = {}
    off = st.find_offset("o", "r", CA, CB, 20.0, rep)
    a = rep["align"]
    assert off == pytest.approx(D, abs=1e-6) and a["path"] == "picture" and a["confirmed_at"] == "after"
    # what it cost on this synthetic clip: a few seconds of all-frame picture and the keyframes of one search range
    assert a["decoded_s"] <= 14 and a["frames"] < 600 and a["took_s"] < 5
    # the quick window's read of the replacement (50 s with its search) is today's; the full window's 120 s is never read
    assert max(c[3] for c in w.calls if c[0] == "env" and c[1] == "r") <= 50


def test_original_with_no_sound_at_all_is_lined_up_by_picture(monkeypatch):
    World(monkeypatch, sound_end=0.0)
    rep = {}
    assert st.find_offset("o", "r", CA, CB, 20.0, rep) == pytest.approx(D, abs=1e-6)
    assert rep["align"]["path"] == "picture" and max(r[2] for r in rep["align"]["reads"] if r[0] == "donor") <= 50


def test_picture_confirms_before_the_gap_when_there_is_none_after_it(monkeypatch):
    World(monkeypatch)
    rep = {}
    assert st.find_offset("o", "r", CA, CB, 0.0, rep) == pytest.approx(D, abs=1e-6)
    assert rep["align"]["confirmed_at"] == "earlier"


def test_a_replacement_that_is_cut_otherwise_after_the_gap_is_refused(monkeypatch):
    World(monkeypatch, donor_after=D + 0.2)
    with pytest.raises(st.Refuse) as e:
        st.find_offset("o", "r", CA, CB, 20.0, {})
    assert not isinstance(e.value, st.OrigRefuse)


def test_an_unrelated_replacement_is_refused_not_blamed_on_the_original(monkeypatch):
    World(monkeypatch, unrelated=True)
    with pytest.raises(st.Refuse) as e:
        st.find_offset("o", "r", CA, CB, 20.0, {})
    assert not isinstance(e.value, st.OrigRefuse)


def test_repeated_shots_have_no_clear_winner(monkeypatch):
    World(monkeypatch, period=3.0)  # the same 3 s over and over: any multiple of 3 s fits
    with pytest.raises(st.Refuse):
        st.find_offset("o", "r", CA, CB, 20.0, {})


def test_black_original_is_the_originals_fault(monkeypatch):
    World(monkeypatch, flat=True)
    with pytest.raises(st.OrigRefuse):
        st.find_offset("o", "r", CA, CB, 20.0, {})


def test_two_places_with_sound_are_matched_before_any_picture(monkeypatch):
    # the sound before the gap is gone; two other places have it and agree: the audio decides, nothing of the picture is read
    w = World(monkeypatch)
    probes = {"o": lambda lo: (lo < 100 or lo > 1300) and lo >= 0}
    monkeypatch.setattr(w, "sound_times", lambda p, lo, dur: [lo + 0.1] if probes["o"](lo) else [])
    monkeypatch.setattr(st, "sound_times", w.sound_times)
    monkeypatch.setattr(w, "sound_end", 1e9)
    env = w.envelope
    monkeypatch.setattr(st, "envelope", lambda p, s, d, *a, **k: [] if p == "o" and 100 < s < 1300 else env(p, s, d))
    rep = {}
    off = st.find_offset("o", "r", CA, CB, 20.0, rep)
    assert abs(off - D) < 0.003 and rep["align"]["path"] == "elsewhere" and len(rep["align"]["places"]) == 2
    assert not [c for c in w.calls if c[0] == "grey"]


def test_healthy_file_takes_todays_path_and_reads(monkeypatch):
    # clear short window confirmed after the gap: the same two align calls as before, no probe, no picture
    seen = []

    def fake(po, pr, ws, wlen, search=15.0, off0=0.0, reads=None, fine=False):
        seen.append((po, round(ws, 3), round(wlen, 3), search))
        return 1.0, 0.9
    monkeypatch.setattr(st, "align", fake)
    for name in ("sound_times", "grey_frames"):
        monkeypatch.setattr(st, name, lambda *a, **k: pytest.fail("a healthy file reads no packet index and no picture"))
    st.find_offset("o", "r", 600.0, 700.0, 20.0, {})
    assert seen == [("o", 600.0 - 2 - st.QUICK_ALIGN_S, st.QUICK_ALIGN_S, 15.0), ("o", 700.5, 20.0, 2.0)]
    seen.clear()  # unclear short window: the full one, then after the gap
    monkeypatch.setattr(st, "align", lambda po, pr, ws, wlen, search=15.0, off0=0.0, reads=None, fine=False:
                        seen.append((ws, wlen, search)) or ((1.0, 0.4) if wlen == st.QUICK_ALIGN_S else (1.0, 0.7)))
    st.find_offset("o", "r", 600.0, 700.0, 20.0, {})
    assert seen == [(600.0 - 2 - 20.0, 20.0, 15.0), (600.0 - 2 - 90, 90.0, 15.0), (700.5, 20.0, 2.0)]


def test_quiet_quick_window_with_sound_further_back_still_gets_the_full_window(monkeypatch):
    # the quick window has none but the rest of the 90 s has: today's full window decides (and is read)
    seen = []

    def fake(po, pr, ws, wlen, search=15.0, off0=0.0, reads=None, fine=False):
        seen.append(wlen)
        if wlen == st.QUICK_ALIGN_S and search == 15.0:
            raise st.NoOrigAudio("no audio to match")
        return 1.0, 0.8
    monkeypatch.setattr(st, "align", fake)
    monkeypatch.setattr(st, "sound_times", lambda p, lo, dur: [lo + 0.1] if lo < 560 else [])
    rep = {}
    assert st.find_offset("o", "r", 600.0, 700.0, 20.0, rep) == 1.0
    assert rep["align"]["path"] == "full" and seen == [20.0, 90.0, 20.0]


def test_silent_original_window_is_no_sound_not_a_mismatch(monkeypatch):
    # an all-zero window gives confidence exactly 0: that was a Refuse blaming the donor
    monkeypatch.setattr(st, "envelope", lambda path, start, dur, track=0, rate=1000: [0] * int(dur * rate) if path == "o" else [1.0] * int(dur * rate))
    monkeypatch.setattr(st, "sound_times", lambda *a: [])
    monkeypatch.setattr(st, "lineup_by_picture", lambda *a: 3.5)
    assert st.find_offset("o", "r", 600.0, 700.0, 20.0, {}) == 3.5


def test_a_real_mismatch_with_sound_is_refused_as_before(monkeypatch):
    monkeypatch.setattr(st, "align", lambda *a, **k: (1.0, 0.2))
    with pytest.raises(st.Refuse):
        st.find_offset("o", "r", 600.0, 700.0, 20.0, {})


def test_no_audio_error_is_a_tool_error_for_other_callers():
    assert issubclass(st.NoOrigAudio, st.ToolError) and not issubclass(st.NoOrigAudio, st.Refuse)
    with pytest.raises(st.NoOrigAudio):
        st.best_lag([], [1.0], 5)


def test_sound_times_reads_the_packet_index_where_a_track_ends_early(tmp_path):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    f = str(tmp_path / "a.nut")  # raw 16x16 pictures (no video encode) for 12 s, 4 s of sound: every picture a keyframe, so it seeks (nut: mkv takes no raw pictures)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=gray:s=16x16:r=5:d=12", "-f", "lavfi",
                    "-i", "sine=d=4", "-c:v", "rawvideo", "-c:a", "pcm_s16le", f], check=True)
    near = st.sound_times(f, 1.0, 1.5)
    assert near and min(near) >= 0.99 and max(near) < 2.5
    assert st.sound_times(f, 8.0, 1.5) == []


def test_sound_times_seeks_and_does_not_read_the_movie_from_its_start(tmp_path):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg") or not os.path.exists("/proc/self/io"):
        pytest.skip("no ffmpeg or no byte count")
    f, raw = str(tmp_path / "a.mkv"), str(tmp_path / "a.nut")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=gray:s=320x240:r=5:d=40", "-f", "lavfi",
                    "-i", "sine=d=40", "-pix_fmt", "yuv420p", "-c:v", "rawvideo", "-c:a", "ac3", raw], check=True)
    # raw pictures (no video encode) copied into an mkv: its index lists the picture track alone, as in a movie
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", raw, "-c", "copy", "-allow_raw_vfw", "1", f], check=True)

    def read_so_far():
        return int(open("/proc/self/io").read().split()[1])  # rchar, finished children included
    n = read_so_far()
    ts = st.sound_times(f, 35.0, 1.5)
    assert ts and 34.9 <= min(ts) and max(ts) < 36.5
    assert read_so_far() - n < os.path.getsize(f) / 4  # it lies at 7/8 of the file


def test_every_path_gives_livestitch_what_its_plan_log_reads(monkeypatch):
    # livestitch logs al["path"], al["confidence"] and each read's (who, ..., seconds) of prep["align"] whenever it has reads
    for kw, tail in ((dict(), 20.0), (dict(sound_end=0.0), 20.0)):
        World(monkeypatch, **kw)
        rep = {}
        st.find_offset("o", "r", CA, CB, tail, rep)
        al = rep["align"]
        assert al["reads"] and isinstance(al["confidence"], float)
        "%s %.2f %s" % (al["path"], al["confidence"], "/".join("%s%.1f" % (r[0][0], r[3]) for r in al["reads"]))


def test_a_picture_after_the_gap_that_does_not_match_is_refused_for_that(monkeypatch):
    World(monkeypatch, bad_after=True)
    with pytest.raises(st.Refuse, match="does not match ours") as e:
        st.find_offset("o", "r", CA, CB, 20.0, {})
    assert not isinstance(e.value, st.OrigRefuse)


def test_two_places_with_sound_that_disagree_are_refused(monkeypatch):
    w = World(monkeypatch, sound_end=1e9)
    monkeypatch.setattr(st, "sound_times", lambda p, lo, dur: [lo + 0.1] if 0 <= lo < 100 else [])
    sig = w.sig

    def env(p, s, d, *a, **k):
        if p == "o":
            return [] if 100 < s < 1300 or s > 1300 else [sig(s + i / 1000) for i in range(int(d * 1000))]
        lag = D if s < 30 else D + 0.2  # the replacement is cut otherwise between the two places
        return [sig(s + i / 1000 - lag) for i in range(int(d * 1000))]
    monkeypatch.setattr(st, "envelope", env)
    with pytest.raises(st.Refuse, match="two places") as e:
        st.find_offset("o", "r", CA, CB, 20.0, {})
    assert not isinstance(e.value, st.OrigRefuse)
