"""A lost stretch filled with another encode's own pictures (copied.py), with real HEVC clips from ffmpeg."""
import json
import random
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from tiering.offload import copied
from tiering.offload import stitch as st

NEED_FF = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
FPS, CLIP_S, N = 24, 12, 3  # a film is the same 12 s clip three times, a jump point every 2 s
GOP = "open-gop=%d:keyint=48:min-keyint=24:bframes=4:scenecut=0:crf=14:log-level=none"
AVC = ["-c:v", "libx264", "-crf", "14", "-x264-params", "open-gop=1:keyint=48:min-keyint=24:bframes=3:scenecut=0"]  # an IDR every 12 s


def _ff(*a):
    r = subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *map(str, a)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]


def _roomier(path, more):
    """`more` bytes unused before each jump point but the first: a film whose own pictures took that much more"""
    m, buf = st.MkvLayout(str(path)), bytearray(path.read_bytes())
    at = sorted(p for _t, p in m.vcues())[1:]
    for r in m.cue_refs:
        for o, v in st._fixed(r["pos_at"], r["pos_len"], r["pos"], r["pos"] + more * sum(p <= m.seg + r["pos"] for p in at)):
            buf[o] = v
    buf[m.seg - 7:m.seg] = (int.from_bytes(buf[m.seg - 7:m.seg], "big") + more * len(at)).to_bytes(7, "big")  # the Segment's size
    for p in reversed(at):
        buf[p:p] = st.void(more)
    m.f.close()
    path.write_bytes(buf)


def _film(tmp, name, open_gop, late=0.0, no_key=(), room=0):
    """a film of one of the two HEVC encodes (open_gop None: of the H.264 one), `late` seconds later than the clock of the picture; no_key: the seconds at which its
    index and its pictures name no jump point"""
    clip, out = tmp / ("clip%s.mp4" % open_gop), tmp / name
    if not clip.exists():
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=192x108:rate=24:duration=12", "-y",
                            *(AVC if open_gop is None else ["-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1", "-x265-params",
                                                            GOP % open_gop]), str(clip)],
                           capture_output=True)
        assert not r.returncode, r.stderr[-200:]
    (tmp / "list.txt").write_text("file '%s'\n" % clip * N)
    _ff("-f", "concat", "-safe", 0, "-i", tmp / "list.txt", "-f", "lavfi", "-i",
        "anoisesrc=d=%d:c=white:r=48000:seed=7,volume='0.05+0.95*lt(mod(t*t,3),1)':eval=frame" % (CLIP_S * N),
        "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "ac3", "-b:a", "96k", "-output_ts_offset", late, "-reserve_index_space", 4096, out)
    if room:
        _roomier(out, room)
    if no_key:
        m = st.MkvLayout(str(out))
        t0, buf = m.vcues()[0][0], bytearray(out.read_bytes())
        gone = [t for t, _p in m.vcues() if round((t - t0) / 1000) in no_key]
        for cp, _dp, ep, tr, t in st.block_index(buf[m.vcues()[0][1]:m.end], m.vcues()[0][1]):
            if tr == m.vtrack and t in gone:
                _i, p = st.read_id(buf, ep)
                _n, p = st.read_size(buf, p)
                buf[p + 3] &= 0x7F
        for r in m.cue_refs:
            if r["track"] == m.vtrack and r["t"] in gone:  # its CuePoint becomes a Void
                at = buf.rfind(b"\xbb", 0, r["t_at"])
                buf[at] = st.VOID
        m.f.close()
        out.write_bytes(buf)
    return str(out)


def _pictures(path):
    """[(ms, md5)] of every picture a player shows"""
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-copyts", "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough",
                        "-f", "framemd5", "-"], capture_output=True, text=True)
    assert r.returncode == 0 and not r.stderr, r.stderr[-800:]
    tb = next(x for x in r.stdout.splitlines() if x.startswith("#tb 0:")).split()[-1].split("/")
    rows = [x.split(",") for x in r.stdout.splitlines() if x and x[0] != "#"]
    return [(round(int(x[2]) * int(tb[0]) * 1000 / int(tb[1])), x[5].strip()) for x in rows]


def _rebuild(monkeypatch, tmp, orig, donor, a, b, **more):
    plan = st.plan
    monkeypatch.setattr(st, "plan", lambda a, *r: plan(SimpleNamespace(**vars(a), pictures=True, **more), *r))
    out = str(tmp / "out")
    code = st.main(["--orig", orig, "--repl", donor, "--t0", str(a - 0.5), "--len", str(b - a), "--out", out, "--synth-lost"])
    rep = json.load(open(out + "/report.json"))
    assert (code, rep["result"]) == (0, "ok"), rep
    return rep, out + "/stitched.mkv"


def _every_moment_once(orig, donor, stitched, a, b, late=0.0, same=False):
    """outside [a, b) seconds the original's pictures, inside the donor's, each moment exactly once"""
    o, d, s = _pictures(orig), _pictures(donor), _pictures(stitched)
    assert len(s) == len(o) == FPS * CLIP_S * N
    assert [t for t, _h in s] == [t for t, _h in o]
    ms, other = round(late * 1000), 0
    for (t, h), (_t, ho) in zip(s, o):
        if a * 1000 - 5 <= t < b * 1000 - 5:
            assert h in [x for u, x in d if abs(u - ms - t) <= 2], t
            other += h != ho
        else:
            assert h == ho, t
    assert same or other > (b - a) * FPS / 2  # the two encodes differ, but for a key frame here and there


def _cues_name_jump_points(path):
    """every index entry of the picture leads a player to a picture it can start with, at that picture's time"""
    m, pk = st.read_stream(path)
    keys = {round(t, 3) for tr, t, k, _d, _du in pk if tr == m.vtrack and k}
    at = [round(r["t"] * m.scale / st.NS, 3) for r in m.cue_refs if r["track"] == m.vtrack]
    m.f.close()
    assert at == sorted(at) and set(at) <= keys


@NEED_FF
@pytest.mark.parametrize("ours, theirs, a, b", [
    (1, 0, 12, 16),  # ours goes on with a CRA at the end: marked as a broken link, the pictures it loses come from the other
    (None, None, 12, 24),  # H.264, both with a jump point every 12 s
    (0, 1, 20, 24),  # the other starts with a CRA: its leading pictures are dropped, ours before it show those moments
])
def test_a_lost_stretch_takes_the_other_encodes_own_pictures(monkeypatch, tmp_path, ours, theirs, a, b):
    monkeypatch.setattr(st, "video_cmd", lambda *a, **k: pytest.fail("an encode was started"))
    orig, donor = _film(tmp_path, "o.mkv", ours, room=9000), _film(tmp_path, "d.mkv", theirs, late=0.5)
    rep, out = _rebuild(monkeypatch, tmp_path, orig, donor, a, b, no_hash_copy=True)
    assert rep["encoder"] == copied.ENC and [s["strategy"] for s in rep["strategy"]][0] == copied.ENC
    _every_moment_once(orig, donor, out, a, b, 0.5, same=ours is None)
    _cues_name_jump_points(out)
    ck = rep["checks"]
    assert ck["bytes_identical_outside_gap"] and all(x["ok"] for x in ck["seek"]) and ck["ffmpeg_errors"]["stitched"]["count"] == 0


def _asked(monkeypatch, tmp, orig, donor, a, b):
    """(the real plan, its arguments for the lost stretch [a, b) seconds, with the other release's pictures allowed and no CPU encode)"""
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    plan, got = st.plan, []

    def keep(x, *r):
        got.append(x)
        raise st.Refuse("only its arguments")
    with monkeypatch.context() as m:
        m.setattr(st, "plan", keep)
        st.main(["--orig", orig, "--repl", donor, "--t0", str(a - 0.5), "--len", str(b - a), "--out", str(tmp / "x"), "--synth-lost"])
    (tmp / "w").mkdir()
    return plan, SimpleNamespace(**vars(got[0]), pictures=True, no_hash_copy=True)


def _refused(monkeypatch, tmp, orig, donor, a, b, **more):
    """why its pictures are not taken; the plan goes on to an encode, as without them"""
    plan, x = _asked(monkeypatch, tmp, orig, donor, a, b)
    vars(x).update(more)
    with pytest.raises(st.OrigRefuse, match="CPU video encodes are off"):
        plan(x, {}, str(tmp / "w"))
    return x.refused


@NEED_FF
def test_copies_with_other_jump_points_are_joined_only_where_both_have_one(monkeypatch, tmp_path):
    """The lab joined each file at its own nearest jump point and showed up to 6 s twice. Here ours has one at 14 and 18 s,
    the other copy only at 12, 16, 20 and 24 s, and at 20 s pictures shown before it are stored behind it."""
    gone = [s for s in range(2, CLIP_S * N, 2) if s % 4]
    orig, donor = _film(tmp_path, "o.mkv", 0, room=9000), _film(tmp_path, "d.mkv", 1, late=0.5, no_key=gone)
    plan, a = _asked(monkeypatch, tmp_path, orig, donor, 14, 18)
    a.may_move = None
    with pytest.raises(st.OrigRefuse, match="CPU video encodes are off"):  # today's rebuild: an encode
        plan(a, {}, str(tmp_path / "w"))
    a.may_move = 0, 1 << 40
    with pytest.raises(copied.MoveEnds) as e:
        plan(a, {}, str(tmp_path / "w"))
    at = {p: round(t / 1000) for t, p in st.MkvLayout(orig).vcues()}
    assert (at[e.value.A], at[e.value.B]) == (12, 24)
    rep, out = _rebuild(monkeypatch, tmp_path, orig, donor, 12, 24)
    assert rep["encoder"] == copied.ENC
    _every_moment_once(orig, donor, out, 12, 24, 0.5)
    _cues_name_jump_points(out)


@NEED_FF
def test_on_a_fixed_grid_the_offset_comes_from_sound_and_picture_not_from_the_jump_points(monkeypatch, tmp_path):
    """Both files have a jump point every 2 s from 0 on, so all of them agree on an offset of 0; but the film runs 2 s earlier in
    the other one (look 5117: in 21 of 108 pairs every jump point agreed on a wrong offset)."""
    monkeypatch.setattr(st, "video_cmd", lambda *a, **k: pytest.fail("an encode was started"))
    orig, donor = _film(tmp_path, "o.mkv", 1, room=9000), str(tmp_path / "d.mkv")
    _ff("-ss", 3, "-i", _film(tmp_path, "whole.mkv", 0), "-map", "0", "-c", "copy", "-reserve_index_space", 4096, donor)  # from the jump point at 2 s on
    t, u = ([x[0] for x in copied.cues(st.MkvLayout(p))] for p in (orig, donor))
    assert all(min(abs(x - y) for y in t) < 0.05 for x in u)
    rep, out = _rebuild(monkeypatch, tmp_path, orig, donor, 12, 16, no_hash_copy=True)
    assert rep["encoder"] == copied.ENC
    _every_moment_once(orig, donor, out, 12, 16, _pictures(donor)[0][0] / 1000 - 2)
    _cues_name_jump_points(out)


@NEED_FF
@pytest.mark.parametrize("ours, theirs, why", [  # the picture (by its number) each film shows as its n-th; every jump point of both agrees on an offset of 0
    (lambda n: max(n, 288), lambda n: max(n - 5, 288), "before the stretch do not show"),  # nothing moves before it, and the other film runs 0.2 s later
    (lambda n: n, lambda n: n + (n >= 340), "behind it"),  # one picture less in the stretch: the sound behind it would allow that
    (lambda n: min(n, 350), lambda n: min(n, 350), "behind the stretch do not show"),
])
def test_pictures_that_do_not_show_one_offset_on_both_sides_are_not_taken(monkeypatch, tmp_path, ours, theirs, why):
    orig, donor = _film(tmp_path, "o.mkv", 1, room=9000), _film(tmp_path, "d.mkv", 0)
    real = st.grey_frames
    every = {p: [b for _t, b in real(p, 0, 99)] for p in (orig, donor)}

    def grey(path, *a, **k):
        b, shown = (every[donor], theirs) if path == donor else (every[orig], ours)
        grain = lambda t: random.Random("%s %.3f" % (path == donor, t)).choices((0, 1), (4, 1), k=576)  # noqa: E731  # no two encodes give the same picture
        return [(t, bytes(min(255, x + g) for x, g in zip(b[min(shown(round(t * FPS)), len(b) - 1)], grain(t)))) for t, _b in real(path, *a, **k)]
    monkeypatch.setattr(st, "grey_frames", grey)
    assert why in _refused(monkeypatch, tmp_path, orig, donor, 12, 16)


def _reads(monkeypatch, then=lambda pk: pk):
    """the list of what is read of the other file, each (from, to) in seconds; then: what becomes of each read's pictures"""
    got, real = [], copied.read
    monkeypatch.setattr(copied, "read", lambda m, x, y, waits=None: got.append((round(x[0]), round(y[0]))) or then(real(m, x, y, waits)))
    return got


@NEED_FF
def test_a_viewer_who_waits_waits_no_longer_for_pictures_that_are_not_taken(monkeypatch, tmp_path):
    orig, donor = _film(tmp_path, "o.mkv", 1, room=9000), _film(tmp_path, "d.mkv", 0)
    plan, a = _asked(monkeypatch, tmp_path, orig, donor, 12, 20)
    got = _reads(monkeypatch)

    def why(waits, orig=orig, most=20000):
        got.clear()
        monkeypatch.setattr(copied, "WAIT_BYTES", most)
        vars(a).update(orig=orig, waits=waits, refused=None)
        try:
            plan(a, {}, str(tmp_path / "w"))
        except st.OrigRefuse:
            return a.refused
    assert why(None) is None and got == [(12, 14), (14, 20)]
    with monkeypatch.context() as m:  # nothing is read or looked at for it
        m.setattr(copied, "looks", lambda *a: pytest.fail("a look at its pictures"))
        assert "a viewer waits" in why(lambda: True, most=1 << 20) and got == []
        m.setattr(copied, "MAX_BYTES", 20000)
        assert "before the first piece" in why(None) and got == []  # the index tells
    came = [False, False, False, False]
    assert "before the first piece" in why(lambda: not came or came.pop(0)) and got  # one who comes while it is read
    came = [False, False, False, False]
    assert why(lambda: not came or came.pop(0), most=1 << 20) is None  # the little that is left is here sooner than an encode
    full = _film(tmp_path, "full.mkv", 1)  # ours has no room to spare, and the other one is no smaller
    assert "by its index" in why(None, orig=full) and got == [(12, 14)]


@NEED_FF
def test_a_copy_that_breaks_off_or_changes_its_headers_gives_way_to_an_encode(monkeypatch, tmp_path):
    orig, donor = _film(tmp_path, "o.mkv", 1, room=9000), _film(tmp_path, "d.mkv", 0)
    sets = st.parse_cp(copied.HEVC, st.MkvLayout(donor).tracks[1]["private"])
    other = bytearray(next(x for x in sets["nals"] if st.nal_type(copied.HEVC, x) == 34))
    other[-2] ^= 0x10
    got = _reads(monkeypatch, lambda pk: pk if len(got) == 1 else [(pk[0][0], True, st.length_prefixed([bytes(other)], sets["nal_len"]) + pk[0][2])] + pk[1:])
    assert "PPS differs" in _refused(monkeypatch, tmp_path, orig, donor, 12, 16)
    (tmp_path / "w").rmdir() if not any((tmp_path / "w").iterdir()) else shutil.rmtree(tmp_path / "w")

    def gone(pk):
        if len(got) > 1:
            raise OSError("the server went away")
        return pk
    monkeypatch.undo()
    got = _reads(monkeypatch, gone)
    assert "went away" in _refused(monkeypatch, tmp_path, orig, donor, 12, 16)


def test_the_offset_is_taken_only_when_no_other_one_fits_as_well():
    at = lambda xs: [(x, 0, 0) for x in xs]  # noqa: E731
    cuts = [1.0, 3.25, 4.5, 9.0, 11.75]
    got, later = copied.common(at(cuts), at([x + 0.513 for x in cuts] + [20.0]), 0.5, 1 / 24)
    assert len(got) == 5 and round(later, 3) == 0.513
    every = lambda n, by: at([x * by for x in range(n)])  # noqa: E731
    with pytest.raises(st.Refuse, match="too few"):  # one a second and one every 6 s, 1.04 s apart: with the true offset none is shared
        copied.common(every(600, 1.0), at([x * 6.0 + 1.041 for x in range(100)]), 0.0, 1 / 24)
    assert copied.common(every(600, 1.0), every(600, 1.0), 2.0, 1 / 24)[1] == 2.0  # never the one most of them agree on
    for theirs in ([x + 0.56 for x in cuts],  # every one a picture late: these are not the same moments
                   [x / 4 for x in range(60)]):  # one every 6 pictures: other offsets fit as well
        with pytest.raises(st.Refuse, match="too few"):
            copied.common(at([x / 4 for x in range(60)] if theirs[1] == 0.25 else cuts), at(theirs), 0.0 if theirs[1] == 0.25 else 0.5, 1 / 24)


def test_pictures_go_to_an_earlier_place_when_their_own_is_full():
    ivs = [{"t": k * 2000, "end_t": k * 2000 + 2000, "pos": k * 1000, "end_pos": k * 1000 + 1000} for k in range(4)]
    pics = lambda *n: [(k * 2000 + 100 * j, j == 0, b"x" * 100) for k, c in enumerate(n) for j in range(c)]  # noqa: E731
    size = lambda got: [len(x) for x in got]  # noqa: E731
    fit = lambda p, other=0: copied.spread(ivs, 1, p, lambda i: other, 1000000)  # noqa: E731
    assert size(fit(pics(5, 5, 5, 5))) == [5, 5, 5, 5]
    got = fit(pics(5, 5, 5, 12))
    assert size(got) == [5, 5, 8, 9] and sum(got, []) == pics(5, 5, 5, 12)  # in their order, none lost
    assert size(fit(pics(5, 9, 9, 11))) == [7, 9, 9, 9]  # from place to place
    assert fit(pics(10, 5, 5, 5)) is None  # before the first there is none
    assert fit(pics(5, 5, 5, 12), other=500) is None  # the sound is counted
    far = [(t + 5500 * (t >= 6000), k, d) for t, k, d in pics(5, 5, 5, 12)]
    assert fit(far) is None  # longer before its moment than a player holds


def test_another_format_is_never_mixed_in(monkeypatch):
    sps = {"tier": 0, "level_idc": 120}
    monkeypatch.setattr(st, "hevc_sps_fields", lambda x: dict(sps, **({"tier": 1} if x[2:] == b"high" else {"level_idc": 180} if x[2:] == b"fast" else {})))
    monkeypatch.setattr(st, "parse_cp", lambda codec, cp: {"nal_len": 4, "nals": [b"\x42\x01" + cp]})
    vt = {"codec": copied.HEVC, "w": 1920, "h": 1080, "private": b"", "dv": None}
    vs = {"pix_fmt": "yuv420p10le", "color_transfer": "smpte2084", "sample_aspect_ratio": "1:1"}
    hdr = {"dv": False, "hdr10plus": False}
    why = lambda rt={}, rv={}, h={}: copied.blocker(vt, {**vt, **rt}, vs, {**vs, **rv}, hdr, lambda: {**hdr, **h})  # noqa: E731
    assert why() is None
    for kw, want in (({"rt": {"codec": "V_AV1"}}, "codec"), ({"rt": {"h": 800}}, "size"), ({"rv": {"pix_fmt": "yuv420p"}}, "pix_fmt"),
                     ({"rv": {"color_transfer": "arib-std-b67"}}, "color_transfer"), ({"rt": {"dv": (8, 1)}}, "Dolby Vision"),
                     ({"rv": {"side_data_list": [{"side_data_type": "Frame Cropping", "crop_top": 8}]}}, "area"),
                     ({"h": {"hdr10plus": True}}, "HDR10"), ({"rt": {"private": b"high"}}, "level"), ({"rt": {"private": b"fast"}}, "level")):
        assert want in why(**kw), kw
