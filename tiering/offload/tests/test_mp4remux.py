"""mp4remux: fake ffmpeg/ffprobe, Radarr/Plex notify and DB; real files in tmp_path."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from offload import mp4remux, runner  # noqa: E402


class Proc:
    def __init__(self, out="", rc=0):
        self.stdout, self.returncode = out, rc


class Ffmpeg:
    """Stands in for subprocess.run. md5s: hashes the .mkv reports (the .mp4 reports H1)."""

    def __init__(self, mkv_hash="H1", dv_src=False, dv_cfg=True, fail_remux=False):
        self.mkv_hash, self.dv_src, self.dv_cfg, self.fail_remux = mkv_hash, dv_src, dv_cfg, fail_remux
        self.cmds = []

    def __call__(self, cmd, **kw):
        self.cmds.append(cmd)
        if cmd[0] == "ffprobe":
            mkv = cmd[-1].endswith(".part")
            v = {"codec_type": "video", "codec_tag_string": "dvh1" if self.dv_src and not mkv else "hvc1"}
            if mkv and self.dv_src and self.dv_cfg:
                v["side_data_list"] = [{"side_data_type": "DOVI configuration record"}]
            return Proc(json.dumps({"streams": [v], "format": {"duration": "100.0"}}))
        if "framemd5" in cmd:
            h = self.mkv_hash if cmd[cmd.index("-i") + 1].endswith(".part") else "H1"
            return Proc(f"#tb 0: 1/24\n#tb 1: 1/48\n0, 0, 0, 1, 10, {h}\n1, 0, 0, 1, 5, A1\n")
        if self.fail_remux:
            return Proc(rc=1)
        open(cmd[-1], "wb").write(b"mkv")
        return Proc()


class State:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    def update_if(self, db, id, expect, **f):
        self.calls.append(f)
        return self.ok

    def note_only_follow(self, db, old, new):
        pass


@pytest.fixture
def env(tmp_path):
    mp4 = tmp_path / "Movie.mp4"
    mp4.write_bytes(b"mp4data")
    row = {"id": "a1", "state": "whole", "lib_path": "/share/Movie.mp4", "kind": "movie"}
    return tmp_path, mp4, row


def go(env, notify=None, idle=True, **kw):
    tmp, mp4, row = env
    st = kw.pop("state", State())
    ff = kw.pop("ff", Ffmpeg())
    n = notify or (lambda r, p: {"arr": "RescanMovie 7", "plex": "scanned folder"})
    r = mp4remux.remux_row(None, row, str(mp4), state=st, notify=n, plex_idle=lambda r: idle,
                           run=ff, free=lambda p: 1 << 40, **kw)
    return r, st, ff


def test_happy_path(env):
    tmp, mp4, _ = env
    (what, why), st, ff = go(env)
    assert (what, why) == ("remuxed", "/share/Movie.mkv")
    assert (tmp / "Movie.mkv").exists() and not mp4.exists()
    assert not list(tmp.glob("*.part")) and not list(tmp.glob("*.swapold"))
    assert st.calls == [{"lib_path": "/share/Movie.mkv"}]
    assert any("-c:s" in c and "srt" in c for c in ff.cmds)  # a stream copy, text subtitles converted


def test_hash_mismatch_refuses_and_cleans_up(env):
    tmp, mp4, _ = env
    (what, why), st, _ = go(env, ff=Ffmpeg(mkv_hash="BAD"))
    assert what == "refused" and "hashes" in why
    assert mp4.exists() and not list(tmp.glob("*.mkv*")) and st.calls == []


def test_streaming_skips(env):
    tmp, mp4, _ = env
    (what, _), st, ff = go(env, idle=False)
    assert what == "skipped" and mp4.exists() and ff.cmds == []


def test_dv_without_config_refuses(env):
    tmp, mp4, _ = env
    (what, why), _, _ = go(env, ff=Ffmpeg(dv_src=True, dv_cfg=False))
    assert what == "refused" and "Dolby" in why
    assert mp4.exists() and not list(tmp.glob("*.mkv*"))


def test_dv_with_config_is_kept(env):
    assert go(env, ff=Ffmpeg(dv_src=True, dv_cfg=True))[0][0] == "remuxed"


def test_no_space_refuses(env):
    tmp, mp4, row = env
    r = mp4remux.remux_row(None, row, str(mp4), state=State(), notify=None, plex_idle=lambda r: True,
                           run=Ffmpeg(), free=lambda p: 10)
    assert r[0] == "refused" and mp4.exists()


@pytest.mark.parametrize("arr", ["skipped: no arr item owns this path", "failed: ArrError"])
def test_failure_after_rename_rolls_back(env, arr):
    tmp, mp4, _ = env
    calls = []

    def notify(r, p):
        calls.append(p)
        return {"arr": arr, "plex": "scanned folder"} if len(calls) == 1 else {}

    (what, why), st, _ = go(env, notify=notify)
    assert what == "refused" and "notify" in why
    assert mp4.read_bytes() == b"mp4data" and not list(tmp.glob("*.mkv*")) and not list(tmp.glob("*.swapold"))
    assert st.calls[-1] == {"lib_path": "/share/Movie.mp4"} and calls == ["/share/Movie.mkv", "/share/Movie.mp4"]


def test_db_failure_rolls_back(env):
    tmp, mp4, _ = env
    (what, _), _, _ = go(env, state=State(ok=False))
    assert what == "refused" and mp4.exists() and not (tmp / "Movie.mkv").exists()


def test_flag_off_changes_nothing(env):
    tmp, mp4, row = env
    r = runner.Runner.__new__(runner.Runner)
    r.cfg = runner.Config(db="x", tierfs_mount="/t", manifests="m", stub_roots="s")
    assert r.cfg.mp4_remux is False
    assert r._mp4_remux(None, row, str(mp4), {}) is False and mp4.read_bytes() == b"mp4data"


def test_a_refused_mp4_is_not_remuxed_again(env, monkeypatch):
    # a refusal costs a full copy and two hash reads: the next nights leave it to the normal path
    tmp, mp4, row = env
    r = runner.Runner.__new__(runner.Runner)
    r.cfg = runner.Config(db="x", tierfs_mount="/t", manifests="m", stub_roots="s", mp4_remux=True)
    kv, calls = {}, []
    r._kv_get = lambda db, k, default=None: kv.get(k, default)
    r._kv_set = lambda db, k, v: kv.__setitem__(k, v)
    r.state, r._plex_idle = State(), lambda row: True
    from offload import mp4stitch, notify
    monkeypatch.setattr(mp4stitch, "is_mp4", lambda p: True)
    monkeypatch.setattr(notify, "notify_from_env", lambda: None)
    monkeypatch.setattr(mp4remux, "remux_row", lambda *a, **k: calls.append(1) or ("refused", "packet hashes differ"))
    assert r._mp4_remux(None, row, str(mp4), {}) is True and len(calls) == 1
    assert r._mp4_remux(None, row, str(mp4), {}) is False and len(calls) == 1
    mp4.write_bytes(b"a new download")  # another file at the path: asked again
    assert r._mp4_remux(None, row, str(mp4), {}) is True and len(calls) == 2
