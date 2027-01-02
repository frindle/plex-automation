"""Sound prints: made once, named by the hash, never touching an offload, never through a link or a hollow file."""
import gzip
import json
import os
import subprocess

import pytest

from tiering.offload import ops, soundprint as sp
from tiering.offload.tests.test_ops import ID, env  # noqa: F401

pytestmark = pytest.mark.skipif(b"chromaprint" not in subprocess.run(
    ["ffmpeg", "-hide_banner", "-muxers"], capture_output=True).stdout, reason="no chromaprint muxer")
SHA = "ab" * 32


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(sp, "DIR", str(tmp_path / "prints"))
    monkeypatch.setattr(sp, "counts", {"made": 0, "missing": 0, "failed": 0})
    monkeypatch.delenv("TIERING_SOUND_PRINTS", raising=False)


def mkv(path, tracks):
    """tracks: [(freq, language, default)]: 8 s sines as WAV, muxed by copy (the suite never encodes on the CPU)."""
    cmd = ["ffmpeg", "-v", "error", "-y"]
    for i, (f, _l, _d) in enumerate(tracks):
        w = f"{path}.{i}.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=f={f}:r=22050:d=8",
                        "-c:a", "pcm_s16le", w], check=True)
        cmd += ["-i", w]
    for i in range(len(tracks)):
        cmd += ["-map", str(i)]
    for i, (_f, lang, d) in enumerate(tracks):
        cmd += [f"-metadata:s:a:{i}", f"language={lang}", f"-disposition:a:{i}", "default" if d else "0"]
    subprocess.run(cmd + ["-c", "copy", str(path)], check=True)
    return str(path), os.path.getsize(path)


def test_made_once_named_by_hash_and_right_track(tmp_path):
    p, size = mkv(tmp_path / "a.mkv", [(440, "fre", True), (880, "eng", False)])
    assert sp.make(p, SHA, size) == "made"
    assert sorted(os.listdir(sp.DIR)) == [SHA + ".fp.gz", SHA + ".json"]
    meta = json.load(open(os.path.join(sp.DIR, SHA + ".json")))
    assert meta["track"] == 1 and meta["language"] == "eng" and meta["size"] == size and meta["channels"] == 1
    assert meta["codec"] == "pcm_s16le" and "ffmpeg" in meta["tool"] and 7.5 < meta["duration"] < 8.5
    assert not any(str(tmp_path) in str(v) for v in meta.values())  # no path
    assert len(gzip.decompress(open(os.path.join(sp.DIR, SHA + ".fp.gz"), "rb").read())) % 4 == 0
    assert sp.make(p, SHA, size) == "have" and sp.counts == {"made": 1, "missing": 0, "failed": 0}


def test_pick_english_then_default_then_first():
    s = [{"tags": {"language": "fre"}}, {"tags": {"language": "ENG"}}]
    assert sp.pick(s)[0] == 1
    s = [{}, {"disposition": {"default": 1}}]
    assert sp.pick(s)[0] == 1 and sp.pick([{}, {}])[0] == 0 and sp.pick([]) == (None, None)


def test_error_and_missing_muxer_are_quiet(tmp_path, monkeypatch):
    p, size = mkv(tmp_path / "a.mkv", [(440, "eng", True)])
    monkeypatch.setattr(sp, "_run", lambda *a: (_ for _ in ()).throw(OSError("boom")))
    sp._muxer.clear()
    assert sp.make(p, SHA, size) == "missing"  # the look for the muxer failed: no muxer
    monkeypatch.setattr(sp, "_muxer", [True])
    assert sp.make(p, SHA, size) == "failed" and sp.counts["failed"] == 1
    monkeypatch.setattr(sp, "_muxer", [False])
    assert sp.make(p, SHA, size) == "missing"
    assert not os.path.exists(sp.DIR)


def test_time_limit_is_a_failure(tmp_path, monkeypatch):
    p, size = mkv(tmp_path / "a.mkv", [(440, "eng", True)])
    monkeypatch.setattr(sp, "LIMIT_S", 0.001)
    assert sp.make(p, SHA, size) == "failed"


def test_nothing_through_a_link_or_for_a_hollow_or_changed_file(tmp_path, monkeypatch):
    p, size = mkv(tmp_path / "a.mkv", [(440, "eng", True)])
    monkeypatch.setattr(sp, "_muxer", [True])
    monkeypatch.setattr(sp, "_run", lambda *a: pytest.fail("ffmpeg must not read it"))
    link = str(tmp_path / "l.mkv")
    os.symlink(p, link)
    assert sp.make(link, SHA, size) == "missing"
    hollow = str(tmp_path / "h.mkv")
    with open(hollow, "wb") as f:
        f.write(b"x" * 4096)
        f.truncate(size)
    assert sp.make(hollow, SHA, size) == "missing"
    assert sp.make(p, SHA, size + 1) == "missing"
    assert sp.counts["missing"] == 3


def test_switch_off(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERING_SOUND_PRINTS", "0")
    assert sp.make(str(tmp_path / "none"), SHA, 1) == "off" and sp.counts["missing"] == 0


def test_offload_makes_the_print_from_the_whole_file_and_survives_its_failure(env, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(sp, "make", lambda *a: seen.append((a, os.path.getsize(a[0]))))
    assert env.offload().ok
    (path, sha, size), at = seen[0][0], seen[0][1]
    assert sha == env.sha and size == len(env.data) == at and path == env.stub


def test_offload_unharmed_when_the_print_blows_up(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sp, "_run", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(sp, "_muxer", [True])
    assert env.offload().ok and sp.counts["failed"] + sp.counts["missing"] == 1
