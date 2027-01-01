"""A live rebuild's donor may be of any resolution class: the same first, then higher, then lower.
Its picture is cropped, scaled and padded into ours (tonemapped when it is HDR and ours is not),
with the framing proved; a whole-file swap keeps the same-class rules."""
import dataclasses
import os
import random
import subprocess
import sys
import threading
from fractions import Fraction
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_substitute as TS  # noqa: E402
from fakes_intake import FakeNewznab, make_nzb  # noqa: E402
from test_substitute_swap import facts  # noqa: E402

from tiering.offload import newznab as nz  # noqa: E402
from tiering.offload import qualify as q  # noqa: E402
from tiering.offload import stitch as st  # noqa: E402

GB = 1_000_000_000


# ---- same_cut: donor against swap

@pytest.mark.parametrize("tracks,ok", [
    ([("truehd", 8)], True),
    ([("dts", 8, True), ("truehd", 8)], True),  # the rebuild's pick_stream takes our codec among equals
    ([("dts", 8, True)], True),  # the encoder writes 7.1 from any lossless donor
    ([("truehd", 6)], False),  # another layout: no rung 1b frames
    ([("flac", 8, True)], True),
    ([("ac3", 6, False)], False),  # lossy and fewer channels
])
def test_a_truehd_track_of_ours_takes_any_lossless_donor_of_its_channels(tmp_path, monkeypatch, tracks, ok):
    w = TS.world(tmp_path, monkeypatch)
    tr = lambda c, ch, ll=True: {"lang": "eng", "codec": c, "channels": ch, "lossless": ll}  # noqa: E731
    own, new = facts(audio_tracks=[tr("truehd", 8)]), facts(audio_tracks=[tr(*x) for x in tracks])
    why = w.sub.same_cut(own, new, w.deps, donor=True)
    assert (why is None) is ok
    assert (w.sub.same_cut(own, new, w.deps) is None) is ok  # a swap and a donor have the same sound bar


def test_another_class_is_a_donor_but_never_a_swap(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    for new in (facts(width=3840, height=2160), facts(width=1280, height=720), facts(width=3840, height=1600)):
        assert "resolution" in w.sub.same_cut(facts(), new, w.deps)
        assert w.sub.same_cut(facts(), new, w.deps, donor=True) is None


def test_a_smaller_picture_by_its_size_is_a_donor_but_never_a_swap(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    own, new = facts(size=10 * GB, vcodec="h264"), facts(size=GB, vcodec="h264")
    assert "smaller picture" in w.sub.same_cut(own, new, w.deps)
    assert w.sub.same_cut(own, new, w.deps, donor=True) is None


def test_an_sdr_release_never_fills_our_hdr_picture(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    own = facts(hdr=["pq"])
    for new in (facts(hdr=[]), facts(width=3840, height=2160, hdr=[])):
        assert "HDR10" in w.sub.same_cut(own, new, w.deps, donor=True)
    assert "HDR10" in w.sub.same_cut(own, facts(hdr=[]), w.deps)


def test_our_dolby_vision_over_hdr10_needs_only_hdr10_in_a_donor(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    own, new = facts(hdr=["dv", "pq"]), facts(width=3840, height=2160, hdr=["pq"])
    assert w.sub.same_cut(own, new, w.deps, donor=True) is None
    assert "Dolby Vision" in w.sub.same_cut(own, facts(hdr=["pq"]), w.deps)
    # a Dolby Vision picture with no HDR10 under it (profile 5) still never fills an SDR one
    assert "profile 5" in w.sub.same_cut(facts(hdr=[]), facts(hdr=["dv"]), w.deps, donor=True)


def test_a_donor_still_needs_the_same_cut_and_sound(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    assert "cut" in w.sub.same_cut(facts(), facts(width=3840, height=2160, duration_s=6000.0), w.deps, donor=True)
    assert "first sound" in w.sub.same_cut(facts(), facts(width=1280, height=720, audio=["fra", "eng"]),
                                           w.deps, donor=True)


@pytest.mark.parametrize("donor", [True, False])
def test_a_planned_alternative_of_another_class_is_imported_only_as_a_donor(tmp_path, monkeypatch, donor):
    w = TS.world(tmp_path, monkeypatch, found=None)
    monkeypatch.setattr(w.sub, "nzb_named_resolution", lambda raw: 2160 if raw == b"p1,p2" else 0)
    d = dataclasses.replace(w.deps, probe=lambda head: {}, donor=donor)
    w.sub.choose(w.db, {**w.row, "release_name": "Movie.2000.1080p.BluRay"}, d, True)
    assert bool(w.importer.calls and w.importer.calls[0][0] == b"p1,p2") is donor


# ---- the search order: same, then higher, then lower

ROW = {"release_name": "Movie.2020.1080p.WEB-DL.H264-GRP", "title": "Movie", "year": 2020, "size": 4 * GB}
RELS = [("Movie.2020.720p.WEB-DL.H264-AAA", 2 * GB), ("Movie.2020.2160p.WEB-DL.x265-BBB", 12 * GB),
        ("Movie.2020.1080p.WEB-DL.H264-CCC", 4 * GB), ("Movie.2020.480p.WEB-DL.H264-DDD", GB)]


def tried(fit_kw, takes=()):
    s = FakeNewznab({f"g{i}": {"title": t, "nzb": make_nzb([f"m{i}@t"]), "size": n} for i, (t, n) in enumerate(RELS)})
    ix = nz.NewznabClient([nz.Indexer("one", s.url, "nzkey")])
    order = []

    def accept(rel, raw):
        order.append(rel.title.split(".")[2])
        return None if order[-1] in takes else "not this one"
    try:
        sc = q.score_restore(ROW, ix, frozenset({"own@t"}), stop_at=1, verify=lambda raw: True,
                             fit=q.Fit(accept=accept, max_refused=10, **fit_kw))
    finally:
        s.close()
    return order, sc


def test_a_donor_search_tries_the_same_class_then_higher_then_lower():
    order, sc = tried({"donor": True})
    assert order == ["1080p", "2160p", "720p"]  # 480p: below 720p, an SD upscale
    assert sc["why"].get("below the quality floor") == 1


def test_a_lower_class_is_taken_only_when_nothing_else_is_left():
    order, sc = tried({"donor": True}, takes=("2160p", "720p"))
    assert order == ["1080p", "2160p"] and "2160p" in sc["candidate"]["title"]
    order, sc = tried({"donor": True}, takes=("720p",))
    assert order == ["1080p", "2160p", "720p"] and "720p" in sc["candidate"]["title"]


def test_a_swap_search_keeps_the_same_class():
    order, sc = tried({})
    assert order == ["1080p"]
    assert sc["why"].get("another resolution by its name") == 1


# ---- the filters that put a donor's picture into ours

def test_a_scope_donor_with_bars_goes_into_our_barred_frame():
    f = st.donor_vf((1920, 1080), (1920, 800, 0, 140), (3840, 2160), (3840, 1600, 0, 280))
    assert f == {"pre_vf": "crop=3840:1600:0:280", "fit": (1920, 800), "post_vf": "pad=1920:1080:0:140:black"}
    v = dict(fps=Fraction(24000, 1001), w=1920, h=1080, **f)
    assert st.video_filter(v) == ("crop=3840:1600:0:280,fps=24000/1001,scale=1920:800:flags=lanczos,"
                                  "pad=1920:1080:0:140:black")


def test_a_full_frame_donor_of_another_size_is_only_scaled():
    assert st.donor_vf((1920, 1080), (1920, 1080, 0, 0), (3840, 2160), (3840, 2160, 0, 0)) == {}
    assert st.donor_vf((3840, 2160), (3840, 2160, 0, 0), (1280, 720), (1280, 720, 0, 0)) == {}


@pytest.mark.parametrize("ra", [(3840, 2160, 0, 0), (3840, 1920, 0, 120), (2880, 2160, 480, 0)])
def test_a_donor_framed_otherwise_is_refused(ra):
    # ours 2.40:1 inside its bars; an open-matte 16:9, an IMAX 2:1 and a 4:3 donor
    with pytest.raises(st.Refuse, match="framed otherwise"):
        st.donor_vf((1920, 1080), (1920, 800, 0, 140), (3840, 2160), ra)


def test_a_donor_within_one_percent_of_our_aspect_is_taken():
    f = st.donor_vf((1920, 1080), (1920, 800, 0, 140), (3840, 2160), (3840, 1616, 0, 272))
    assert f["fit"] == (1920, 800)


def test_the_tonemap_runs_on_the_smaller_picture():
    tone = st.tonemap_vf({"color_transfer": "smpte2084", "color_space": "bt2020nc", "color_primaries": "bt2020",
                          "color_range": "tv"}, "yuv420p")
    assert tone.startswith("zscale=tin=smpte2084:min=bt2020nc:pin=bt2020:rin=limited:t=linear")
    assert "tonemap=tonemap=hable" in tone and tone.endswith("format=yuv420p")
    big = st.donor_vf((1920, 1080), (1920, 800, 0, 140), (3840, 2160), (3840, 1600, 0, 280), tone=tone)
    assert big["post_vf"] == tone + ",pad=1920:1080:0:140:black" and tone not in big["pre_vf"]
    small = st.donor_vf((3840, 2160), (3840, 2160, 0, 0), (1920, 1080), (1920, 1080, 0, 0), tone=tone)
    assert small == {"pre_vf": tone}


def test_hlg_is_tonemapped_from_its_own_transfer():
    tone = st.tonemap_vf({"color_transfer": "arib-std-b67"}, "yuv420p10le")
    assert "tin=arib-std-b67:min=bt2020nc:pin=bt2020:rin=limited" in tone and tone.endswith("format=yuv420p10le")


def test_our_command_is_unchanged_without_donor_filters():
    v = dict(enc="libx264", fps=Fraction(24000, 1001), w=1920, h=1080, pix_fmt="yuv420p", primaries="bt709",
             trc="bt709", space="bt709", range="tv", hdr={"master": None, "cll": None}, x264=[], x265=[], preset=None)
    cmd = st.video_cmd(v, "in.mkv", 1.0, 2.0, 4e6, 8e6, 8e6, [], "out.mkv")
    assert cmd[cmd.index("-vf") + 1] == "fps=24000/1001,scale=1920:1080:flags=lanczos"


# ---- donor_fit: what the plan adds for a replacement

OURS = {"color_transfer": "bt709", "pix_fmt": "yuv420p", "sample_aspect_ratio": "1:1"}
PQ = {"color_transfer": "smpte2084", "color_space": "bt2020nc", "color_primaries": "bt2020", "color_range": "tv"}


@pytest.fixture
def tools(monkeypatch):
    seen = {"filters": [], "areas": {}, "grey": {}}

    def no_run(cmd, check=True):
        raise AssertionError("ffmpeg run for a donor that needs nothing: %s" % cmd[:3])
    monkeypatch.setattr(st, "run", no_run)
    monkeypatch.setattr(st, "need_filters", lambda names: seen["filters"].append(tuple(names)))
    monkeypatch.setattr(st, "active_area", lambda path, s, d, w, h, keys=True, vi=0, **_:
                        seen["areas"].get((path, keys), seen["areas"].get(path, (w, h, 0, 0))))
    monkeypatch.setattr(st, "grey_frames", lambda path, s, d, vf="", vi=0, **_: seen["grey"][path])
    return seen


def frames(seed, t0=0.0, n=40, flat=False, gain=1.0, lift=0):
    rnd = random.Random(seed)
    out = []
    for i in range(n):
        px = [16] * (st.GREY_W * st.GREY_H) if flat else [rnd.randrange(30, 220) for _ in range(st.GREY_W * st.GREY_H)]
        out.append((t0 + i / 24, bytes(min(255, int(x * gain) + lift) for x in px)))
    return out


def test_a_donor_of_our_size_and_transfer_changes_nothing(tools):
    rep = {}
    assert st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 1920, "height": 1080,
                                                                    "color_transfer": "bt709"}, rep) == {}
    assert rep == {} and tools["filters"] == []


def test_an_sdr_donor_for_our_hdr_file_is_refused(tools):
    with pytest.raises(st.Refuse, match="not HDR"):
        st.donor_fit("o", "r", 600.0, 0.0, (3840, 2160), {**OURS, **PQ},
                     {"width": 1920, "height": 1080, "color_transfer": "bt709"}, {})


@pytest.mark.parametrize("ours, theirs", (("smpte2084", "arib-std-b67"), ("arib-std-b67", "smpte2084")))
def test_an_hlg_donor_and_a_pq_file_do_not_mix(tools, ours, theirs):
    with pytest.raises(st.Refuse, match="another kind of HDR"):
        st.donor_fit("o", "r", 600.0, 0.0, (3840, 2160), {**OURS, **PQ, "color_transfer": ours},
                     {"width": 3840, "height": 2160, **PQ, "color_transfer": theirs}, {})


def test_an_hdr_donor_of_our_size_for_our_hdr_file_is_not_tonemapped(tools):
    assert st.donor_fit("o", "r", 600.0, 0.0, (3840, 2160), {**OURS, **PQ}, {"width": 3840, "height": 2160, **PQ},
                        {}) == {}


def test_an_hdr_donor_of_our_size_is_tonemapped_for_our_sdr_file(tools):
    rep = {}
    f = st.donor_fit("o", "r", 600.0, 0.0, (1920, 1080), OURS, {"width": 1920, "height": 1080, **PQ}, rep)
    assert f == {"pre_vf": st.tonemap_vf(PQ, "yuv420p")} and rep["donor"]["tonemap"] == "smpte2084"
    assert tools["filters"] == [("zscale", "tonemap")]


def test_a_4k_scope_donor_is_fitted_and_its_framing_proved(tools):
    tools["areas"].update(o=(1920, 800, 0, 140), r=(3840, 1600, 0, 280))
    tools["grey"].update(o=frames(1, t0=596.5), r=frames(1, t0=598.0, gain=0.8, lift=12))
    rep = {}
    f = st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 3840, "height": 2160}, rep)
    assert f == {}  # the same bars in the same frame: the whole frame, so a scene behind the gap without bars keeps its edges
    assert rep["donor"]["framing"] < 0.05 and tools["filters"] == [("cropdetect",)]
    tools["areas"].update(r=(3840, 1600, 0, 0))
    f = st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 3840, "height": 1600}, {})
    assert f == {"fit": (1920, 800), "post_vf": "pad=1920:1080:0:140:black"}


def test_a_donor_of_our_size_is_fitted_when_only_ours_is_cropped_by_its_container(tools):
    cut = {"side_data_type": "Frame Cropping", "crop_top": 0, "crop_bottom": 0, "crop_left": 120, "crop_right": 120}
    ours = {**OURS, "sample_aspect_ratio": "16:15", "side_data_list": [cut]}
    tools["areas"].update(o=(3600, 2160, 120, 0))
    tools["grey"].update(o=frames(1, t0=596.5), r=frames(1, t0=598.0))
    donor = {"width": 3840, "height": 2160}
    assert st.donor_fit("o", "r", 600.0, 1.5, (3840, 2160), ours, donor, {}) == {"fit": (3600, 2160), "post_vf": "pad=3840:2160:120:0:black"}
    assert st.donor_fit("o", "r", 600.0, 1.5, (3840, 2160), ours, {**donor, "side_data_list": [cut]}, {}) == {}


def test_a_donor_whose_picture_differs_from_ours_is_refused(tools):
    tools["areas"].update(o=(1920, 800, 0, 140), r=(3840, 1600, 0, 280))
    tools["grey"].update(o=frames(1, t0=596.5), r=frames(2, t0=598.0))
    rep = {}
    with pytest.raises(st.Refuse, match="framed otherwise"):
        st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 3840, "height": 2160}, rep)
    assert rep["donor"]["framing"] > 1.0  # unrelated pictures: about sqrt 2


def test_an_open_matte_donor_is_cut_to_our_picture_and_proved(tools):
    tools["areas"].update(o=(1920, 800, 0, 140), r=(3840, 2160, 0, 0))
    tools["grey"].update(o=frames(1, t0=596.5), r=frames(1, t0=598.0))
    f = st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 3840, "height": 2160}, {})
    assert f == {"pre_vf": "crop=3840:1600:0:280", "fit": (1920, 800), "post_vf": "pad=1920:1080:0:140:black"}


def test_a_donor_with_less_picture_than_ours_goes_inside_ours_with_bars(tools, monkeypatch):
    tools["areas"].update(o=(1920, 1080, 0, 0), r=(3840, 1600, 0, 280))  # ours IMAX 16:9, theirs scope
    mid, other = frames(1, t0=596.5), frames(2, t0=598.0)
    # the cut donor (its middle 16:9) is not our picture; the whole donor is the middle band of ours
    monkeypatch.setattr(st, "grey_frames", lambda path, s, d, vf="", vi=0, **_: {
        ("o", ""): frames(3, t0=596.5), ("o", "crop=1920:800:0:140"): mid,
        ("r", "crop=2844:1600:498:280"): other, ("r", "crop=3840:1600:0:280"): frames(1, t0=598.0)}[(path, vf)])
    rep = {}
    f = st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 3840, "height": 2160}, rep)
    assert f == {"pre_vf": "crop=3840:1600:0:280", "fit": (1920, 800), "post_vf": "pad=1920:1080:0:140:black"}
    assert rep["donor"]["boxed"] is True


def test_a_donor_that_is_not_our_picture_either_way_is_refused(tools):
    tools["areas"].update(o=(1920, 1080, 0, 0), r=(3840, 1600, 0, 280))
    tools["grey"].update(o=frames(1, t0=596.5), r=frames(2, t0=598.0))
    with pytest.raises(st.Refuse, match="framed otherwise"):
        st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 3840, "height": 2160}, {})


def test_a_dark_keyframe_is_read_again_over_every_frame(tools):
    # live 12-13: keyframes were dark at the sides (1.667:1); every frame of both shows the whole picture
    tools["areas"].update({("r", True): (1200, 720, 40, 0)}, r=(1280, 720, 0, 0))
    tools["grey"].update(o=frames(1, t0=596.5), r=frames(1, t0=598.0, gain=0.8, lift=12))
    assert st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 1280, "height": 720}, {}) == {}


def _tex(w, h, k=0):
    return bytes((x * 37 + y * 91 + (x * y) % 23 * 11 + k) % 200 + 30 for y in range(h) for x in range(w))


def _crop(b, w, x, y, cw, ch):
    return b"".join(b[(y + j) * w + x:(y + j) * w + x + cw] for j in range(ch))


def _trios(canvas, cw, ours_at, ow, oh, n=4, scaled=None):
    """made-up frames: ours is the canvas cut at ours_at (or any `ours`), the donor the whole canvas"""
    o = _crop(canvas, cw, ours_at[0], ours_at[1], ow, oh)
    return [(o, canvas, scaled if scaled is not None else bytes((p + 6) % 256 for p in o))] * n


def test_a_donor_larger_than_ours_is_laid_down_at_the_offset_that_matches():
    c = _tex(100, 84)
    assert st.fit_11((96, 80, 0, 0), (100, 84, 0, 0), _trios(c, 100, (2, 2), 96, 80)) == ((96, 80, 0, 0), (96, 80, 2, 2))


def test_a_donor_smaller_than_ours_goes_in_with_bars_at_the_offset_that_matches():
    c = _tex(94, 78)
    o = bytearray(96 * 80)
    for j in range(78):
        o[(j + 2) * 96 + 2:(j + 2) * 96 + 96] = c[j * 94:j * 94 + 94]
    t = [(bytes(o), c, bytes((p + 6) % 256 for p in o))] * 4
    assert st.fit_11((96, 80, 0, 0), (94, 78, 0, 0), t) == ((94, 78, 2, 2), (94, 78, 0, 0))


def test_a_centred_cut_and_the_areas_inside_the_bars_are_kept():
    c = _tex(100, 80)
    assert st.fit_11((96, 80, 4, 2), (100, 80, 6, 0), _trios(c, 100, (2, 0), 96, 80)) == ((96, 80, 4, 2), (96, 80, 8, 0))


def test_no_clear_winner_keeps_the_scaling():
    c = _tex(100, 84)
    ours = _crop(c, 100, 2, 2, 96, 80)
    assert st.fit_11((96, 80, 0, 0), (100, 84, 0, 0), _trios(c, 100, (2, 2), 96, 80, scaled=ours)) is None  # scaling already exact
    assert st.fit_11((96, 80, 0, 0), (100, 84, 0, 0), [(_tex(96, 80), _tex(100, 84, 77), _tex(96, 80, 5))] * 4) is None
    assert st.fit_11((96, 80, 0, 0), (100, 84, 0, 0), []) is None and st.fit_11((95, 80, 0, 0), (100, 84, 0, 0), []) is None


def test_a_picture_with_detail_one_way_only_keeps_the_scaling():
    c = bytes(x * 37 % 200 + 30 for _y in range(84) for x in range(100))  # every line the same: any line offset fits
    assert st.fit_11((96, 80, 0, 0), (100, 84, 0, 0), _trios(c, 100, (2, 2), 96, 80)) is None


def test_an_original_of_an_odd_size_keeps_the_scaling():
    c = _tex(96, 82)  # 4:2:0 rounds an odd pad: the picture would come out a column narrower than ours
    o = b"".join(c[j * 96:j * 96 + 96] + b"\0" for j in range(1, 81))
    t = [(o, c, bytes((p + 60) % 256 for p in o))] * 4
    assert st.fit_11((97, 80, 0, 0), (96, 82, 0, 0), t) is None


def test_our_picture_and_the_donors_are_read_side_by_side(tools, monkeypatch):
    # a viewer waits for the plan: each pair of reads must overlap (one after the other breaks the barrier)
    gate = threading.Barrier(2, timeout=5)
    pic = {"o": frames(1, t0=596.5), "r": frames(1, t0=598.0)}
    monkeypatch.setattr(st, "active_area", lambda path, s, d, w, h, keys=True, vi=0, **_: (
        path == "r" and not keys or gate.wait(), (1920, 1080, 0, 0) if not keys else (1920, 800, 0, 140))[1])  # its keyframes disagree with ours: it alone is read again
    monkeypatch.setattr(st, "grey_frames", lambda path, s, d, vf="", vi=0, **_: (gate.wait(), pic[path])[1])
    assert st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 1920, "height": 1088}, {})
    assert st.video_align("o", "r", 599.5, 1.5)[0] == pytest.approx(1.5, abs=0.05)


def _near_size_tools(tools, monkeypatch, ours, donor, scaled, grey=None):
    tools["grey"].update(o=frames(1, t0=596.5), r=frames(1, t0=598.0))
    t = lambda b, off: [(597.0 + off + i / 24, b) for i in range(5)]  # noqa: E731  the donor's times are ours plus voff
    monkeypatch.setattr(st, "grey_frames", grey or (lambda path, s, d, vf="", vi=0, size=None, **_: (
        tools["grey"][path] if size is None else t(ours, 0) if path == "o" else t(scaled if "scale=" in vf else donor, 1.5))))


def test_donor_fit_lays_a_near_equal_donor_1_to_1_and_says_so(tools, monkeypatch):
    c = _tex(100, 84)
    _near_size_tools(tools, monkeypatch, _crop(c, 100, 2, 2, 96, 80), c, bytes(96 * 80))
    tools["areas"].update(o=(96, 80, 0, 0), r=(100, 84, 0, 0))
    grey, gate = st.grey_frames, threading.Barrier(3, timeout=5)  # the three full-size reads run side by side
    monkeypatch.setattr(st, "grey_frames", lambda *a, size=None, **_: (size and gate.wait(), grey(*a, size=size))[1])
    rep = {}
    f = st.donor_fit("o", "r", 600.0, 1.5, (96, 80), OURS, {"width": 100, "height": 84}, rep)
    assert f == {"pre_vf": "crop=96:80:2:2"} and rep["donor"]["fit11"] == [[96, 80, 0, 0], [96, 80, 2, 2]]
    assert rep["donor"]["filters"] == f


@pytest.mark.parametrize("late", [-1, 1])
def test_a_pan_with_the_offset_one_frame_off_keeps_the_scaling(tools, monkeypatch, late):
    # the picture moves 2 px a frame: the donor's next frame, cut 2 px to the side, is our frame exactly
    c = _tex(140, 84)
    donor = [(598.5 + (i + late) / 24, _crop(c, 140, 20 + 2 * i, 0, 100, 84)) for i in range(-4, 10)]
    ours = [(597.0 + i / 24, _crop(c, 140, 22 + 2 * i, 2, 96, 80)) for i in range(5)]
    _near_size_tools(tools, monkeypatch, b"", b"", b"", lambda path, s, d, vf="", vi=0, size=None, **_: (
        tools["grey"][path] if size is None else ours if path == "o" else
        [(t, bytes(96 * 80)) for t, _b in donor] if "scale=" in vf else donor))
    tools["areas"].update(o=(96, 80, 0, 0), r=(100, 84, 0, 0))
    rep = {}
    today = st.donor_vf((96, 80), (96, 80, 0, 0), (100, 84), (100, 84, 0, 0))
    assert st.donor_fit("o", "r", 600.0, 1.5, (96, 80), OURS, {"width": 100, "height": 84}, rep) == today
    assert rep["donor"]["fit11"] is None


def test_donor_fit_keeps_the_scaling_on_a_doubt_or_a_fault(tools, monkeypatch):
    c = _tex(100, 84)
    ours = _crop(c, 100, 2, 2, 96, 80)
    _near_size_tools(tools, monkeypatch, ours, c, ours)  # the scaling is exact: no clear winner
    tools["areas"].update(o=(96, 80, 0, 0), r=(100, 84, 0, 0))
    today = st.donor_vf((96, 80), (96, 80, 0, 0), (100, 84), (100, 84, 0, 0))
    rep = {}
    assert st.donor_fit("o", "r", 600.0, 1.5, (96, 80), OURS, {"width": 100, "height": 84}, rep) == today
    assert rep["donor"]["fit11"] is None
    monkeypatch.setattr(st, "grey_frames", lambda path, s, d, vf="", vi=0, size=None, **_: 1 / 0 if size else tools["grey"][path])
    assert st.donor_fit("o", "r", 600.0, 1.5, (96, 80), OURS, {"width": 100, "height": 84}, {}) == today
    # more than 8 pixels apart is not tried at all
    _near_size_tools(tools, monkeypatch, ours, c, ours)
    tools["areas"].update(r=(120, 100, 0, 0))
    rep = {}
    st.donor_fit("o", "r", 600.0, 1.5, (96, 80), OURS, {"width": 120, "height": 100}, rep)
    assert "fit11" not in rep["donor"]


def test_cut_to_keeps_the_middle_of_a_wider_or_taller_picture():
    assert st.cut_to((1920, 800, 0, 140), 1.0, (3840, 2160, 0, 0), 1.0) == (3840, 1600, 0, 280)
    assert st.cut_to((1440, 1080, 240, 0), 1.0, (1920, 1080, 0, 0), 1.0) == (1440, 1080, 240, 0)
    assert st.cut_to((1920, 800, 0, 140), 1.0, (3840, 1616, 0, 272), 1.0) == (3840, 1616, 0, 272)


def test_a_fade_too_dark_to_prove_is_taken_when_both_bars_agree(tools):
    tools["grey"].update(o=frames(1, t0=596.5, flat=True), r=frames(1, t0=598.0, flat=True))
    assert st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 1280, "height": 720}, {}) == {}


def test_a_cut_that_cannot_be_proved_is_refused(tools):
    tools["areas"].update(o=(1920, 800, 0, 140), r=(3840, 2160, 0, 0))
    tools["grey"].update(o=frames(1, t0=596.5, flat=True), r=frames(1, t0=598.0, flat=True))
    with pytest.raises(st.Refuse, match="cannot be proved"):
        st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 3840, "height": 2160}, {})


def test_a_missing_filter_refuses_the_release(monkeypatch):
    class R:
        stdout = b"Filters:\n T.. = Timeline support\n ... cropdetect        V->V       Auto-detect\n"
    monkeypatch.setattr(st, "_FILTERS", None)
    monkeypatch.setattr(st, "run", lambda cmd, check=True: R())
    st.need_filters(("cropdetect",))
    with pytest.raises(st.Refuse, match="zscale"):
        st.need_filters(("cropdetect", "zscale"))


def _area_calls(monkeypatch, area):
    calls = []
    monkeypatch.setattr(st, "active_area", lambda path, s, d, w, h, keys=True, vi=0, **_: calls.append((path, keys)) or area(path, keys, w, h))
    return calls


def test_a_file_whose_keyframes_show_its_whole_frame_is_not_read_again(tools, monkeypatch):
    tools["grey"].update(o=frames(1, t0=596.5), r=frames(1, t0=598.0, gain=0.8, lift=12))
    # the donor shows less in its keyframes (a dark one): it is read again, ours was read at every frame already
    calls = _area_calls(monkeypatch, lambda p, keys, w, h: (1200, 720, 40, 0) if p == "r" and keys else (w, h, 0, 0))
    st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 1280, "height": 720}, {})
    assert calls == [("o", False), ("r", True), ("r", False)]
    # both whole: the aspects agree, nothing more is read
    calls = _area_calls(monkeypatch, lambda p, keys, w, h: (w, h, 0, 0))
    st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 1280, "height": 720}, {})
    assert calls == [("o", False), ("r", True)]


def test_a_keyframe_read_that_says_nothing_is_not_taken_for_a_whole_frame(tools, monkeypatch):
    tools["grey"].update(o=frames(1, t0=596.5), r=frames(1, t0=598.0))
    calls = _area_calls(monkeypatch, lambda p, keys, w, h: (1800, 1080, 60, 0) if p == "o" else None if keys else (w, h, 0, 0))
    st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 1280, "height": 720}, {})
    assert calls == [("o", False), ("r", True), ("r", False)]


def test_no_picture_read_of_our_own_file_runs_into_the_gap(tools, monkeypatch):
    # 5207: ffmpeg reads on past a window (a keyframe-only read up to the next keyframe), and scanned 3.7 GB of zeros
    seen = []
    tools["grey"].update(o=frames(1, t0=595.0, n=72), r=frames(1, t0=596.5, n=72, gain=0.8, lift=12))
    grey = st.grey_frames
    monkeypatch.setattr(st, "active_area", lambda path, s, d, w, h, keys=True, vi=0, **_: seen.append((path, keys, s + d)) or (w, h, 0, 0))
    monkeypatch.setattr(st, "grey_frames", lambda path, s, d, vf="", vi=0, **k: seen.append((path, k.get("keys", False), s + d)) or grey(path, s, d))
    st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 1280, "height": 720}, {})
    assert st.video_align("o", "r", st.clear_end(600.0), 1.5)[0] == pytest.approx(1.5, abs=0.05)
    ours = [x for x in seen if x[0] == "o"]
    assert len(ours) == 3 and all(not keys and end <= 598.0 for _, keys, end in ours)
    # a gap in the first seconds keeps the window it had: less film before it than the wider distance needs
    assert (st.clear_end(5.0), st.clear_end(4.9), st.clear_end(5.5, st.PIC_WIN_S)) == (3.0, 4.4, 5.0)


def test_active_area_is_none_when_cropdetect_says_nothing_and_whole_when_it_overshoots(monkeypatch):
    out = []
    monkeypatch.setattr(st, "run", lambda c, **k: subprocess.CompletedProcess(c, 0, b"", out.pop(0)))
    out[:] = [b"", b"crop=0:0:0:0", b"crop=4000:2000:0:0", b"crop=1800:1080:61:0"]
    assert [st.active_area("f", 0, 5, 1920, 1080) for _ in range(4)] == [None, None, (1920, 1080, 0, 0), (1800, 1080, 60, 0)]


NO_CROP = ["-apply_cropping", "codec", "-i"]


@pytest.mark.parametrize("shown, want", [
    (b"Advanced Video options:\n-apply_cropping[:<stream_spec>]  select the cropping to apply\n", NO_CROP),  # 7.1 and newer
    (b"AVCodecContext AVOptions:\n  -apply_cropping    <boolean>    .D.V....... (default true)\n", ["-i"]),  # older: only the codec's own switch
])
def test_a_decode_leaves_the_containers_cropping_to_the_player(monkeypatch, shown, want):
    asked = []
    monkeypatch.setattr(st, "_CODED", None)
    monkeypatch.setattr(st, "run", lambda c, **k: asked.append(c) or subprocess.CompletedProcess(c, 0, shown, b""))
    assert st.coded_in("a.mkv") == st.coded_in("a.mkv") == [*want, "a.mkv"] and len(asked) == 1


def test_every_picture_read_and_encode_takes_the_whole_coded_frame(monkeypatch):
    from tiering.offload import mp4stitch as m4
    cmds = _crop_runs(monkeypatch, [b"crop=3600:2160:120:0", b""])
    monkeypatch.setattr(st, "_CODED", NO_CROP[:2])
    monkeypatch.setattr(st, "intel_node", lambda: "d")
    assert st.active_area("in", 0, 5, 3840, 2160) == (3600, 2160, 120, 0)
    st.grey_frames("in", 0, 5)
    v = dict(enc="hevc_qsv", fps=Fraction(24), w=3840, h=2160, pix_fmt="yuv420p10le", primaries="bt709", trc="bt709", space="bt709",
             range="tv", hdr={"master": None, "cll": None}, x264=[], x265=[], preset=None)
    for gpu in (True, False):
        monkeypatch.setattr(st, "gpu_frames", lambda v, gpu=gpu: gpu)
        cmds += [st.video_cmd(v, "in", 1.0, 2.0, 4e6, 8e6, 8e6, [], "out.mkv"), m4._dec_cmd(SimpleNamespace(gpu=gpu, v=v, repl="in"), 1.0, 24)]
    assert len(cmds) == 6
    for c in cmds:
        assert c[c.index("-i") - 2:c.index("-i") + 2] == [*NO_CROP, "in"], c


def _crop_runs(monkeypatch, outs):
    cmds = []

    def run(c, **k):
        cmds.append(c)
        return subprocess.CompletedProcess(c, 0, b"", outs.pop(0))
    monkeypatch.setattr(st, "run", run)
    monkeypatch.setattr(st, "hw_dec", lambda: ["-hwaccel", "vaapi", "-hwaccel_device", "d"])
    return cmds


def test_a_4k_second_pass_decodes_on_the_gpu_and_searches_every_sixth_frame(monkeypatch):
    cmds = _crop_runs(monkeypatch, [b"crop=3840:2080:0:40"])
    assert st.active_area("f", 0, 20, 3840, 2160, keys=False, step=6) == (3840, 2080, 0, 40)
    c = cmds[0]
    assert c[c.index("-hwaccel_output_format") + 1] == "vaapi" and "-skip_frame" not in c
    assert c[c.index("-vf") + 1].startswith("select='not(mod(n,6))',scale_vaapi=format=p010,hwdownload,format=p010le,format=yuv420p,cropdetect")


def test_a_second_pass_with_no_crop_line_reads_every_frame_as_before(monkeypatch):
    cmds = _crop_runs(monkeypatch, [b"", b"crop=3840:2000:0:80"])
    assert st.active_area("f", 0, 20, 3840, 2160, keys=False, step=6) == (3840, 2000, 0, 80)
    assert "-hwaccel_output_format" not in cmds[1] and cmds[1][cmds[1].index("-vf") + 1].startswith("cropdetect")


def test_a_gpu_pass_with_no_crop_line_logs_why_it_fell_back(monkeypatch, caplog):
    _crop_runs(monkeypatch, [b"Impossible to convert between the formats", b"crop=3840:2000:0:80"])
    with caplog.at_level("INFO"):
        st.active_area("f", 0, 20, 3840, 2160, keys=False, step=6)
    assert "Impossible to convert" in caplog.text


def test_a_1080p_second_pass_keeps_its_command_whatever_the_step(monkeypatch):
    cmds = _crop_runs(monkeypatch, [b"crop=1920:800:0:140"] * 2)
    st.active_area("f", 0, 20, 1920, 1080, keys=False, step=6)
    st.active_area("f", 0, 20, 1920, 1080, keys=False)
    assert cmds[0] == cmds[1] and "select" not in " ".join(cmds[0])


def test_the_second_pass_area_grows_the_keyframe_area_and_runs_with_the_step(tools, monkeypatch):
    assert st.grow_area((1800, 1000, 60, 40), (1920, 800, 0, 140)) == (1920, 1000, 0, 40)
    assert st.grow_area(None, (2, 2, 0, 0)) == (2, 2, 0, 0) and st.grow_area((2, 2, 0, 0), None) == (2, 2, 0, 0)
    tools["grey"].update(o=frames(1, t0=596.5), r=frames(1, t0=598.0, gain=0.8, lift=12))
    steps = []
    # the donor: dark keyframes (a bar too wide), a bright later frame fills the frame
    monkeypatch.setattr(st, "active_area", lambda path, s, d, w, h, keys=True, vi=0, step=1: steps.append((path, keys, step)) or (
        (1200, 720, 40, 0) if keys and path == "r" else (w, h, 0, 0)))
    rep = {}
    st.donor_fit("o", "r", 600.0, 1.5, (1920, 1080), OURS, {"width": 1280, "height": 720}, rep)
    assert ("r", True, 1) in steps and ("r", False, st.AREA_STEP) in steps
    assert [1280, 720, 0, 0] in rep["donor"]["area"] and [1200, 720, 40, 0] not in rep["donor"]["area"]


def test_a_sampled_4k_pass_that_stays_barred_while_the_areas_disagree_reads_every_frame(tools, monkeypatch):
    tools["grey"].update(o=frames(1, t0=596.5), r=frames(1, t0=598.0, gain=0.8, lift=12))
    monkeypatch.setattr(st, "hw_dec", lambda: ["-hwaccel", "vaapi"])
    steps = []
    # ours 4K: keyframes and every 6th frame miss a short bright moment, only the every-frame pass sees the whole picture
    monkeypatch.setattr(st, "active_area", lambda path, s, d, w, h, keys=True, vi=0, step=1: steps.append((path, keys, step)) or (
        (w, h, 0, 0) if path == "r" or step == 1 and not keys else (3840, 1600, 0, 280)))
    ovs = dict(OURS, width=3840, height=2160)
    rep = {}
    st.donor_fit("o", "r", 600.0, 1.5, (3840, 2160), ovs, {"width": 1920, "height": 1080}, rep)
    assert ("o", False, 1) in steps and rep["donor"]["area"][1] == [3840, 2160, 0, 0]


def test_a_donor_needs_only_our_english_sound(tmp_path, monkeypatch):
    # Dr. No: the only donor had no Portuguese track of ours and was refused; only English matters
    w = TS.world(tmp_path, monkeypatch)
    tr = lambda lang: {"lang": lang, "codec": "dts", "channels": 6, "lossless": True}  # noqa: E731
    own = facts(audio=["eng", "por"], audio_tracks=[tr("eng"), tr("por")])
    eng = facts(audio=["eng"], audio_tracks=[tr("eng")])
    assert w.sub.same_cut(own, eng, w.deps, donor=True) is None
    pt = facts(audio=["por"], audio_tracks=[tr("por")])
    assert "another language" in w.sub.same_cut(own, pt, w.deps, donor=True)


DARK = (3200, 1606, 320, 234)  # all a dark or narrow scene before the gap showed of our 3840x2074 picture


@pytest.mark.parametrize("donor, seen, pre, post", (
    ((1920, 1036), (1600, 802, 160, 118), None, None),                                     # the same frame, smaller: all of it
    ((1920, 1080), (1600, 802, 160, 140), None, "pad"),                                    # bars of its own above and below
    ((1600, 802), (1600, 802, 0, 0), None, "pad=3840:2074:320:234:black"),                 # nothing outside to show: as before
))
def test_a_dark_or_narrow_scene_before_the_gap_does_not_black_out_the_edges_behind_it(tools, donor, seen, pre, post):
    tools["areas"].update(o=DARK, r=seen)
    tools["grey"].update(o=frames(1, t0=596.5), r=frames(1, t0=598.0))
    rep = {}
    vf = st.donor_fit("o", "r", 600.0, 1.5, (3840, 2074), OURS, {"width": donor[0], "height": donor[1]}, rep)
    (bw, bh, bx, by), (aw, ah, ax, ay) = rep["donor"]["area"]
    if donor == (1600, 802):
        assert post in vf["post_vf"]
        return
    assert (aw, ax) == (3840, 0) and ah >= 2068 and (bw, bx) == (1920, 0) and bh >= 1030
    assert abs((by + bh / 2) / 1.0 - donor[1] / 2) <= 4 and abs(bh / bw - ah / aw) < 0.003
    if donor == (1920, 1036):
        assert not vf.get("pre_vf") and not vf.get("post_vf")


@pytest.mark.parametrize("osz, oa, rsz, ra, sars", (
    ((3840, 2074), (2000, 1000, 920, 536), (1920, 1080), (1000, 496, 460, 292), (1.0, 1.0)),  # grown, the two would differ by more than the tolerance
    ((1920, 1080), (1920, 800, 0, 140), (3840, 2160), (3840, 1600, 0, 300), (1.0, 1.0)),      # the donor's picture sits 10 of our pixels lower
    ((3840, 2160), (2800, 1606, 520, 276), (1280, 720), (934, 536, 173, 92), (1.0, 1.0)),
    ((1440, 1080), (1080, 1080, 180, 0), (1920, 1080), (1440, 1080, 240, 0), (4 / 3, 1.0)),   # anamorphic
    ((3840, 2160), (2880, 2160, 480, 0), (1920, 804), (1440, 804, 240, 0), (1.0, 1.0)),
    ((1920, 800), (1072, 800, 424, 0), (3840, 2160), (2144, 1600, 848, 280), (1.0, 1.0)),
))
def test_opened_out_areas_stay_in_their_frames_and_show_the_same_picture(osz, oa, rsz, ra, sars):
    for (o, a, r, b, sar) in ((osz, oa, rsz, ra, sars), (rsz, ra, osz, oa, sars[::-1])):
        na, nb = st.open_out(o, a, r, b, *sar)
        for (w, h), old, (gw, gh, gx, gy) in ((o, a, na), (r, b, nb)):
            assert 0 <= gx and 0 <= gy and gx + gw <= w and gy + gh <= h and not any(v % 2 for v in (gw, gh, gx, gy) if (gw, gh, gx, gy) != old)
            assert gw >= old[0] - 2 and gh >= old[1] - 2
        for i in (0, 1):  # a corner of the old area lies where it did, to the two pixels cropdetect and even sizes cost in the smaller frame
            k = b[i] / a[i]
            for p_, q_ in ((a[i + 2], b[i + 2]), (a[i + 2] + a[i], b[i + 2] + b[i])):
                assert abs(nb[i + 2] + (p_ - na[i + 2]) * nb[i] / na[i] - q_) <= 2.5 * max(1, k)
        if abs((b[0] * sar[1] / b[1]) / (a[0] * sar[0] / a[1]) - 1) <= st.DONOR_ASPECT_TOL:
            st.donor_vf(o, na, r, nb, *sar)  # and is not refused as framed otherwise
