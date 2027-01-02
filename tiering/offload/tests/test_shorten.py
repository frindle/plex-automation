"""ops.shorten: an offloaded row gives up most of its local head without reading the remote. Whatever stops it, the
row is either as it was or a complete short row, and nothing is punched that an open handle could still read."""
import functools
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_hdrkeep as HK  # noqa: E402
import test_subkeep as SK  # noqa: E402
from test_offload_avi_shapes import make_mp4  # noqa: E402
from test_ops import ID, MIB, MTIME_NS, Crash, Env, FakeReader, _punch_supported, assert_whole  # noqa: E402
from tiering.offload import livestitch, lostcheck, ops, stitch as sx, subkeep  # noqa: E402
from tiering.offload import state as st  # noqa: E402

pytestmark = pytest.mark.skipif(not _punch_supported(), reason="filesystem does not support PUNCH_HOLE")
HEARD_FROM = sx.heard_from  # the suite's films have no sound that decodes: conftest takes it out
PLAY_MS = 3_000_000  # 300 s of it: a tenth of the file
FACTS = ("head_len", "head_b3", "tail_b3", "punch_lo", "punch_hi", "seams_b3", "mtime_ns", "sha256", "state")


def mkv(path):
    data = SK.make_mkv([1_000_000] * 110)[0]
    with open(path, "wb") as f:
        f.write(data)
    return data


def mp4(path):
    return make_mp4(path, 1, kept_codec=True)


def offloaded(root, build=mkv, **kw):
    os.makedirs(root, exist_ok=True)
    e = Env(root, size=MIB)
    e.data = build(e.lib)
    os.utime(e.lib, ns=(MTIME_NS, MTIME_NS))
    e.sha = e.row["sha256"] = hashlib.sha256(e.data).hexdigest()
    e.row["play_ms"] = PLAY_MS
    st.upsert(e.db, e.row)
    r = e.offload(**kw)
    assert r.ok, r
    return e


@pytest.fixture
def env(tmp_path):
    e = offloaded(tmp_path / "a")
    yield e
    e.db.close()


def loaded_head(e):
    """tierfs: what its manifest on disk says, at once"""
    return lambda name: json.load(open(e.manifest))["head_len"] if name == os.path.basename(e.stub) else None


def shorten(e, **kw):
    a = dict(play_ms=PLAY_MS, head_min_s=300, ok=lambda: "", apply=True, open_check=lambda p: [],
             head_of=loaded_head(e), wait_s=0.3)
    a.update(kw)
    return ops.shorten(e.db, ID, str(e.root / "manifests"), **a)


def facts(e, stub=True):
    """everything the shorten may change: the row, the manifest, the chunk list and the local bytes"""
    man = json.load(open(e.manifest))
    man.pop("stub_path")
    return ({k: v for k, v in st.get(e.db, ID).items() if k in FACTS}, man, open(e.chunks, "rb").read(),
            open(e.stub, "rb").read() if stub else None)


def assert_short(e, head):
    row = st.get(e.db, ID)
    assert row["state"] == "offloaded" and row["head_len"] < head and row["punch_lo"] < head
    b = open(e.stub, "rb").read()
    lo, hi = row["punch_lo"], row["punch_hi"]
    assert b[:lo] == e.data[:lo] and b[hi:] == e.data[hi:] and b[lo:hi] == bytes(hi - lo)
    assert os.stat(e.stub).st_mtime_ns == MTIME_NS
    assert st.kv_get(e.db, ops.SHORTEN_KEY + ID) is None


def _raise(e):
    raise e


def stitch_index_is_local(e, row):
    """the stub, holes and all, still opens with the same pictures to jump to as the whole file"""
    from tiering.offload import stitch
    got = []
    for p in (e.stub, str(e.root / "whole.bin")):
        if p != e.stub:
            with open(p, "wb") as f:
                f.write(e.data)
        lay = stitch.open_layout(p)
        got.append(lay.vcues())
        lay.f.close()
    return got[0] == got[1] and max(p for _t, p in got[0]) >= len(e.data) - row["tail_len"]


@pytest.mark.parametrize("build", [mkv, mp4])
def test_a_shortened_row_equals_one_offloaded_with_the_short_head(tmp_path, build):
    a = offloaded(tmp_path / "a", build)
    head = st.get(a.db, ID)["head_len"]
    assert "short" not in facts(a)[1]
    used = os.stat(a.stub).st_blocks * 512
    r = shorten(a)
    assert r.ok, r
    assert_short(a, head)
    row = st.get(a.db, ID)
    assert used - os.stat(a.stub).st_blocks * 512 > (head - row["head_len"]) // 2
    assert row["head_len"] >= len(a.data) // 10 and (head - row["head_len"]) % ops.CHUNK_SIZE == 0
    b = offloaded(tmp_path / "b", build, head_frac=(row["head_len"] - MIB // 2) / len(a.data))
    assert facts(a) == facts(b) and facts(a)[1]["short"] is True  # tierfs asks for its middle sooner
    kept = [f(x.stub, ID) for f in (subkeep.path_for, subkeep.ahash_path) for x in (a, b)]
    assert os.path.exists(kept[0]) and open(kept[0], "rb").read() == open(kept[1], "rb").read()
    assert os.path.exists(kept[2]) == os.path.exists(kept[3]) == (build is mkv)
    assert build is mp4 or open(kept[2], "rb").read() == open(kept[3], "rb").read()
    assert [p for p in os.listdir(a.root / "stubs") if p.endswith((".low", ".tmp"))] == []
    assert a.promote().ok  # the undo
    assert_whole(a)
    a.db.close()
    b.db.close()


def test_hdr_values_are_kept_over_the_longer_range(tmp_path):
    data, starts = HK.mkv()
    (tmp_path / "whole").mkdir()
    want, _ = HK.hdr_keep(tmp_path / "whole", data, starts[2], starts[10])
    got, _ = HK.hdr_keep(tmp_path, data, starts[5], starts[10])
    stub = str(tmp_path / "x.mkv")
    open(stub, "wb").write(data)
    taps = subkeep.low_taps(stub, "x", starts[2], starts[5])
    assert list(taps) == [got]
    HK.feed(taps[got], data)
    assert "error" not in taps[got].commit(HK.SHA)
    subkeep.join(got, starts[2], HK.SHA)
    assert subkeep.load(got, starts[2], starts[10], HK.SHA) == subkeep.load(want, starts[2], starts[10], HK.SHA)
    assert subkeep.load(got, starts[5], starts[10], HK.SHA) == subkeep.load(want, starts[5], starts[10], HK.SHA)
    assert subkeep.low_taps(stub, "x", starts[2], starts[5]) == {}  # again: it covers the range already


POINTS = ["shorten.kept", "shorten.journal", "shorten.chunks", "shorten.manifest", "shorten.facts", "shorten.punch", "utime"]


def crash(e, monkeypatch, at):
    with monkeypatch.context() as m:
        if at == "utime":  # the range is punched, nothing after it ran
            def boom(*a, **k):
                raise Crash(at)
            m.setattr(ops.os, "utime", boom)
        else:
            def point(name):
                if name == at:
                    raise Crash(at)
            m.setattr(ops, "_point", point)
        with pytest.raises(Crash):
            shorten(e)


@pytest.mark.parametrize("at", POINTS)
def test_a_crash_at_any_step_is_taken_back_or_finished(env, monkeypatch, at):
    before, head = facts(env), st.get(env.db, ID)["head_len"]
    crash(env, monkeypatch, at)
    if at != "utime":
        assert facts(env)[3] == before[3]  # not a byte punched before the last step
    assert ops.settle_shorten(env.db, ID, str(env.root / "manifests")) == ""
    if at in ("shorten.punch", "utime"):
        assert_short(env, head)
    else:
        assert facts(env) == before
        assert shorten(env).ok  # and it can be tried again
        assert_short(env, head)
    assert env.promote().ok
    assert_whole(env)


@pytest.mark.parametrize("at", POINTS)
def test_a_promote_right_after_a_crash_brings_the_file_back(env, monkeypatch, at):
    crash(env, monkeypatch, at)
    r = env.promote()
    assert r.ok, r
    assert_whole(env)
    assert st.kv_get(env.db, ops.SHORTEN_KEY + ID) is None


def test_a_crash_while_it_is_taken_back(env, monkeypatch):
    before = facts(env)
    crash(env, monkeypatch, "shorten.facts")
    with monkeypatch.context() as m:
        m.setattr(ops, "_point", lambda n: (_ for _ in ()).throw(Crash(n)) if n == "shorten.back" else None)
        with pytest.raises(Crash):
            ops.settle_shorten(env.db, ID, str(env.root / "manifests"))
    ops.settle_shorten(env.db, ID, str(env.root / "manifests"))
    assert facts(env) == before


def test_a_handle_held_open_over_it_stops_the_punch(env, monkeypatch, tmp_path):
    """tierfs keeps the stub open for every handle it gave out, and its old handles read the given-up range from it"""
    tierfs = str(tmp_path / "tierfs")
    shutil.copy(shutil.which("sleep"), tierfs)
    monkeypatch.setenv("TIERING_PROC_CANARY", "sleep")
    monkeypatch.setattr(ops, "scan_open_holders", functools.partial(ops.scan_open_holders, ignore_unreadable=True))
    before, head = facts(env), st.get(env.db, ID)["head_len"]
    canary = subprocess.Popen(["sleep", "60"])
    with open(env.stub, "rb") as f:
        handle = subprocess.Popen([tierfs, "60"], stdin=f)
    try:
        r = shorten(env, open_check=None)
        assert not r.ok and "held open" in r.reason
        assert facts(env) == before
        handle.kill()
        handle.wait()
        r = shorten(env, open_check=None)
        assert r.ok, r
        assert_short(env, head)
    finally:
        for p in (canary, handle):
            p.kill()
            p.wait()


def test_the_reader_is_looked_for_after_tierfs_has_the_new_head(env):
    """a handle opened before that has the old head: one that is gone by then is no matter, one that came is"""
    seen = []
    taken = loaded_head(env)

    def head_of(name):
        seen.append("tierfs")
        return taken(name)

    def holders(p):
        seen.append(f"holders {json.load(open(env.manifest))['head_len'] < 20 * MIB}")
        return []
    oks = iter(("before", "after"))

    def ok():
        seen.append(next(oks))
        return ""
    assert shorten(env, head_of=head_of, open_check=holders, ok=ok).ok
    assert seen == ["before", "tierfs", "after", "holders True"]


def test_tierfs_that_does_not_take_it_over_stops_the_punch(env):
    before = facts(env)
    r = shorten(env, head_of=lambda name: before[0]["head_len"])
    assert not r.ok and "tierfs" in r.reason
    assert facts(env) == before
    assert not shorten(env, head_of=lambda name: None).ok and facts(env) == before


@pytest.mark.parametrize("nth", [1, 2])
def test_a_precondition_is_asked_before_the_read_and_again_before_the_punch(env, nth):
    before, n = facts(env), []
    r = shorten(env, ok=lambda: "somebody is watching" if n.append(1) or len(n) == nth else "")
    assert not r.ok and r.reason == "somebody is watching" and len(n) == nth
    assert facts(env) == before


def test_a_manifest_another_writer_replaced_is_not_punched_under(env):
    def ok(n=[]):  # noqa: B006
        n.append(1)
        if len(n) == 2:  # the import moved: a write of what was read before
            man = json.load(open(env.manifest))
            ops.write_manifest(str(env.root / "manifests"), {**man, "remote_path": "/r/new.mkv"})
        return ""
    before = facts(env)
    r = shorten(env, ok=ok)
    assert not r.ok and "manifest changed" in r.reason
    after = facts(env)
    assert after[1].pop("remote_path") == "/r/new.mkv" and before[1].pop("remote_path") != "/r/new.mkv"
    assert after == before


def _edit_row(**kw):
    return lambda e: st.upsert(e.db, {**st.get(e.db, ID), **kw})


def _flip(at):
    def do(e):
        with open(e.stub, "r+b") as f:
            f.seek(at)
            b = f.read(1)
            f.seek(at)
            f.write(bytes([b[0] ^ 1]))
        os.utime(e.stub, ns=(MTIME_NS, MTIME_NS))
    return do


def _live(e):
    d = livestitch.work_dir(e.stub, ID)
    os.makedirs(d)
    with open(os.path.join(d, livestitch.STATE), "w") as f:
        json.dump({"jobs": [1]}, f)


@pytest.mark.parametrize("change, kw, why", [
    (_edit_row(state="failed"), {}, "not an offloaded row"),
    (lambda e: os.unlink(e.chunks), {}, "chunk list"),
    (_edit_row(head_b3="0" * 64), {}, "differ"),
    (_edit_row(punch_lo=None, punch_hi=None), {}, "cue-aligned"),
    (lambda e: open(ops.fill_path(str(e.root / "manifests"), ID), "w").close(), {}, "left its state"),
    (_live, {}, "left its state"),
    (None, {"play_ms": None}, "play time"),
    (None, {"head_min_s": 1200}, "short already"),
    (_flip(5), {}, "the local head"),
    (_flip(15 * MIB), {}, "the local head"),
    (lambda e: os.utime(e.stub), {}, "not the file"),
    (lambda e: os.link(e.stub, e.stub + "x"), {}, "not the file"),
])
def test_what_is_not_exactly_an_offloaded_row_is_left_alone(env, change, kw, why):
    if change:
        change(env)
    row, stub = st.get(env.db, ID), open(env.stub, "rb").read()
    man = open(env.manifest).read()
    r = shorten(env, **kw)
    assert not r.ok and why in r.reason, r
    assert open(env.stub, "rb").read() == stub and open(env.manifest).read() == man
    after = st.get(env.db, ID)
    assert {k: after[k] for k in FACTS} == {k: row[k] for k in FACTS}


def test_a_cut_the_live_rebuild_would_refuse_is_left_alone(env, monkeypatch):
    monkeypatch.setenv("TIERING_REBUILD_GATE", "1")
    monkeypatch.setattr("tiering.offload.stitch.lost_blocker", lambda p, a, b: "no frame rate")
    before = facts(env)
    assert "no frame rate" in shorten(env).reason
    assert facts(env) == before


def test_check_changes_nothing_and_a_short_row_is_done(env):
    before = facts(env)
    r = shorten(env, apply=False)
    assert r.ok and r.dry_run and "would free" in r.reason
    assert facts(env) == before
    assert shorten(env).ok
    r = shorten(env)
    assert not r.ok and "short already" in r.reason


@pytest.mark.parametrize("build", [mkv, mp4])
def test_a_fully_remote_row_keeps_its_header_and_a_few_mb(tmp_path, build, monkeypatch):
    from tiering.offload import stitch
    e = offloaded(tmp_path, build)
    head = st.get(e.db, ID)["head_len"]
    if build is mkv:  # cut to minutes before; the small MP4 has no room for both
        assert shorten(e).ok and facts(e)[1]["short"] is True
    short, n = facts(e), []
    with monkeypatch.context() as m:  # stopped with the new manifest in place: all of the old one comes back
        m.setattr(ops, "_point", lambda name: n.append(1) or _raise(Crash()) if name == "shorten.manifest" else None)
        with pytest.raises(Crash):
            shorten(e, head_min_s=0)
    assert n and facts(e) != short
    assert ops.settle_shorten(e.db, ID, str(e.root / "manifests")) == "" and facts(e) == short
    assert shorten(e, head_min_s=0).ok
    assert_short(e, head)
    lay = stitch.open_layout(e.stub)
    t0, first = min(lay.vcues(), key=lambda c: c[1])
    need = max(first + ops.SMALL_START, next((p for t, p in lay.vcues() if (t - t0) * lay.scale >= 15 * stitch.NS), 0))  # the MP4 is 5 s
    lay.f.close()
    got = st.get(e.db, ID)["head_len"]
    assert need <= got < need + ops.CHUNK_SIZE
    assert facts(e)[1]["small"] is True and facts(e)[1]["short"] is False
    assert "short already" in shorten(e, head_min_s=0).reason
    e.db.close()


@pytest.mark.real_lost_gate
def test_the_small_start_holds_the_film_a_rebuild_needs_before_the_gap(tmp_path, monkeypatch):
    """4 MiB of a 4K film are 2 to 4 s: the live rebuild of a gap right behind them was refused"""
    from tiering.offload import stitch
    p = str(tmp_path / "a.mkv")
    with open(p, "wb") as f:
        f.write(SK.make_mkv([3_000_000] * 40)[0])  # 2 s each
    size = os.path.getsize(p)
    at = ops.small_head(p, 80_000)
    lay = stitch.open_layout(p)
    cues = lay.vcues()
    lay.f.close()
    assert at == cues[8][1] and ops.seam_cut(p, size, at, 4 * MIB)[0] == at
    end = cues[-2][1]
    monkeypatch.setattr(stitch, "ffprobe_json", lambda *a: {"streams": [{"r_frame_rate": "1/2"}]})
    assert "before the gap" in stitch.lost_blocker(p, cues[2][1], end)
    assert stitch.lost_blocker(p, at, end) is None


@pytest.mark.parametrize("loud", [0, 20, 90])
def test_a_film_that_opens_quietly_keeps_more_of_its_start(env, monkeypatch, loud):
    """`loud`: the second its sound begins"""
    from tiering.offload import stitch
    monkeypatch.setattr(stitch, "heard_from", HEARD_FROM)
    asked = []
    monkeypatch.setattr(stitch, "envelope", lambda p, start, dur: asked.append(dur) or [
        0 if i < loud * 1000 else 500 + i % 7 * 100 for i in range(int(dur * 1000))])
    before = facts(env)
    r = shorten(env, head_min_s=0)
    assert max(asked) <= 16 + 60
    if loud == 90:
        assert not r.ok and "no sound" in r.reason and facts(env) == before
        return
    lay = stitch.open_layout(env.stub)
    secs = {p: t * lay.scale / stitch.NS for t, p in lay.vcues()}
    lay.f.close()
    lo = secs[st.get(env.db, ID)["punch_lo"]]
    assert r.ok and (26 if loud else 16) <= lo <= (26 if loud else 16) + 10  # + the chunk grid


def test_a_start_that_passes_for_heard_is_matched_in_another_encode(tmp_path):
    """20 s of silence, then a faint noise: real sound through two encoders"""
    from tiering.offload import stitch
    files = []
    for name, codec in (("ours", "ac3"), ("theirs", "aac")):
        files.append(str(tmp_path / f"{name}.mka"))
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "anoisesrc=d=50:c=pink:r=48000:seed=7,volume='0.002*gte(t,20)*(0.05+0.95*lt(mod(t*t,3),1))':eval=frame",
                        "-ac", "2", "-c:a", codec, "-b:a", "192k", files[-1]], check=True)
    cues = [(float(t), t) for t in range(15, 41)]
    got = HEARD_FROM(files[0], cues)
    assert 25 < got < 35
    assert stitch.align(*files, 0.0, 13.0)[1] == 0.0  # the start it would have had
    assert stitch.align(*files, 0.0, got - 2.0)[1] >= stitch.QUICK_CONF and stitch.align(*files, 0.0, got - 5.0)[1] >= stitch.QUICK_CONF
    assert HEARD_FROM(files[0], cues[:10]) is None
    mkv(tmp_path / "mute.mkv")
    assert HEARD_FROM(str(tmp_path / "mute.mkv"), cues) is None  # its sound does not decode


@pytest.mark.parametrize("build", [mkv, mp4])
def test_a_new_offload_keeps_only_the_end_its_index_needs(tmp_path, build, monkeypatch):
    a = offloaded(tmp_path / "a", build)
    monkeypatch.setenv("TIERING_FULLY_REMOTE", "1")
    b = offloaded(tmp_path / "b", build)
    old, new = (st.get(e.db, ID) for e in (a, b))
    assert old["tail_len"] >= ops.TAIL_BASE and new["tail_len"] < 8 * MIB
    assert (len(b.data) - new["tail_len"]) % MIB == 0 and new["punch_hi"] > old["punch_hi"]
    assert stitch_index_is_local(b, new)
    a.db.close()
    b.db.close()


def test_a_stop_of_the_runner_ends_the_read(env):
    before = facts(env)
    r = shorten(env, stop=lambda: True)
    assert not r.ok and r.reason == ops.STOPPED
    assert facts(env) == before
    assert [p for p in os.listdir(env.root / "stubs") if p.endswith((".low", ".tmp"))] == []


@pytest.mark.parametrize("at", ["tierfs", "holders"])
def test_a_viewer_who_comes_during_a_wait_is_not_kept_waiting(env, at):
    before, came = facts(env), []
    t0 = time.monotonic()
    r = shorten(env, wait_s=30, stop=lambda: bool(came), **{
        "tierfs": {"head_of": lambda name: came.append(1)}, "holders": {"open_check": lambda p: came.append(1) or [1]}}[at])
    assert not r.ok and r.reason == ops.STOPPED and time.monotonic() - t0 < 10
    assert facts(env) == before and st.kv_get(env.db, ops.SHORTEN_KEY + ID) is None


def test_the_next_cue_is_looked_for_from_the_new_start(env, monkeypatch):
    """tierfs reads that far ahead before it serves a byte: a gap in the part given up counts from now on"""
    from tiering.offload import stitch
    before = facts(env)
    gaps = {before[0]["head_len"]: 5}
    monkeypatch.setattr(stitch, "cue_keys", lambda stub, head, chunk, end: {"cue_gap": gaps.get(head, 7), "cue_next": "AQI="})
    assert shorten(env).ok and (facts(env)[1]["cue_gap"], facts(env)[1]["cue_next"]) == (7, "AQI=")
    other = offloaded(env.root / "b")
    monkeypatch.setattr(stitch, "cue_keys", lambda *a: {})
    assert shorten(other).ok and not {"cue_gap", "cue_next"} & set(facts(other)[1])
    other.db.close()


def test_a_row_whose_lock_is_taken_is_busy(env):
    with ops._id_lock(env.db, ID) as held:
        assert held
        assert "busy" in shorten(env).reason


def test_tierfs_head_asks_the_address_tierfs_listens_on(monkeypatch):
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/head?name=a%20b.mkv" else 404)
            self.end_headers()
            self.wfile.write(b"1048576\n")

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("TIERFS_HTTP", f"127.0.0.1:{srv.server_port}")
        assert ops.tierfs_head("a b.mkv") == 1048576
        assert ops.tierfs_head("other.mkv") is None
    finally:
        srv.shutdown()
        srv.server_close()
    assert ops.tierfs_head("a b.mkv") is None


def test_a_row_read_before_a_shorten_still_reads_back_right(env):
    """The weekly check loads its rows once a night; the chunk list on disk starts at the new head."""
    old = st.get(env.db, ID)
    assert shorten(env).ok
    for off in (st.get(env.db, ID)["head_len"], old["head_len"]):
        assert ops.recheck_chunk_verdict(old, FakeReader(env.data), off, str(env.root / "manifests")) == "right"


def test_the_lost_check_does_not_put_an_older_manifest_back(env):
    """It asks the remote between reading the manifest and writing it: a shorten can end in between."""
    class Gone:
        def size(self, path):
            assert shorten(env).ok
            raise OSError("status 404")
    lostcheck._manifest_follows(str(env.root / "manifests"), ID, "/r/new.mkv", Gone())
    man = json.load(open(env.manifest))
    assert man["remote_path"] == "/r/new.mkv" and man["head_len"] == st.get(env.db, ID)["head_len"]
