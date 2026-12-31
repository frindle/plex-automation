import os
import re
import threading
from types import SimpleNamespace

import pytest

from tiering.offload import seededout as so, state as st, torrent

DAYS = 86400
PAIRS = [("{r}/disk1/data/Media", "/data/Media"), ("{r}/disk2/data/Media", "/data/Media")]


def test_disk_of_with_the_real_pairs(tmp_path):
    pairs = [("/mnt/disk1/data/Media", "/data/Media"), ("/mnt/disk2/data/Media", "/data/Media")]
    assert torrent.disk_candidates("/data/Downloads/x/a.mkv", pairs) == ["/mnt/disk1/data/Downloads/x/a.mkv", "/mnt/disk2/data/Downloads/x/a.mkv"]
    assert torrent.disk_candidates("/data/Media/m.mkv", pairs)[0] == "/mnt/disk1/data/Media/m.mkv"
    assert torrent.disk_of("/etc/passwd", pairs, exists=lambda p: True) == "/mnt/disk1/etc/passwd"  # no entry names it: still only tried under a disk
    d2 = tmp_path / "disk2/data/Downloads/x"
    d2.mkdir(parents=True)
    (d2 / "a.mkv").write_bytes(b"1")
    real = [(str(tmp_path / f"disk{n}/data/Media"), "/data/Media") for n in (1, 2, 3)]
    assert torrent.disk_of("/data/Downloads/x/a.mkv", real) == str(d2 / "a.mkv")  # a file on the second disk is found
    assert torrent.disk_of("/data/Downloads/none.mkv", real) is None


class Fake:
    def __init__(self, listed):
        self.listed, self.removed, self.down, self.on_remove = listed, [], False, None

    def _call(self, method, *a):
        if self.down:
            raise OSError("down")
        flt = a[0] if a else {}
        ids = flt.get("id")
        return {h: t for h, t in self.listed.items() if not ids or h in ids}

    def remove(self, h, data):
        self.removed.append(h)
        for f in self.listed[h]["_paths"]:
            os.unlink(f)
        if self.on_remove:
            self.on_remove()
        return True


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(so, "BIG", 10)
    monkeypatch.setattr(so, "MIN_LISTED", 1)
    monkeypatch.setattr(so, "KEEP_TOP", 0)
    monkeypatch.setattr(so, "DL_ROOT", re.compile(re.escape(str(tmp_path.resolve())) + r"/disk\d+/data/Downloads/"))
    tmp_path = tmp_path.resolve()
    cfg = SimpleNamespace(path_map=[("/data/Media", str(tmp_path / f"disk{n}/data/Media")) for n in (1, 2)],
                          gate_path_map=[(str(tmp_path / f"disk{n}/data/Media"), "/data/Media") for n in (1, 2)], db=str(tmp_path / "t.db"))
    db = st.open_db(cfg.db)
    for d in ("Media", "Downloads"):
        for n in (1, 2):
            (tmp_path / f"disk{n}/data" / d).mkdir(parents=True)
    alerts = []

    class E(SimpleNamespace):
        def movie(self, name, label="radarr", seeding=30 * DAYS, size=100, link=True, **over):
            lib = tmp_path / "disk1/data/Media" / name
            lib.write_bytes(b"x" * size)
            dl = tmp_path / "disk1/data/Downloads" / name
            if link:
                os.link(lib, dl)
            else:
                dl.write_bytes(b"x" * size)  # a copy, another inode
            st.upsert(db, {"id": name, "lib_path": f"/data/Media/{name}", "size": size, "state": "whole"})
            t = {"name": name, "label": label, "save_path": "/data/Downloads", "progress": 100, "is_finished": True,
                 "seeding_time": seeding, "files": [{"path": name, "size": size}], "_paths": [str(dl)]}
            t.update(over)
            self.d.listed["h-" + name] = t
            return lib, dl

        def run(self, two=None):
            return so.run_once(cfg, db, lambda r: True, self.d, lambda *a, **k: alerts.append((a, k)), threading.Event(), sleep=lambda s: None, two=two)

    return E(d=Fake({}), db=db, alerts=alerts, cfg=cfg)


def test_a_seeded_out_torrent_goes_and_the_library_file_keeps_one_name(env):
    lib, dl = env.movie("a.mkv")
    assert env.run() == 1 and env.d.removed == ["h-a.mkv"]
    assert os.stat(lib).st_nlink == 1 and not dl.exists()
    ev = env.db.execute("SELECT kind, detail FROM events WHERE id='a.mkv'").fetchone()
    assert ev["kind"] == "torrent_removed" and '"seeding_days": 30' in ev["detail"] and "h-a" not in ev["detail"]


@pytest.mark.parametrize("over", [
    {"label": "manual"}, {"label": ""}, {"seeding": 20 * DAYS}, {"is_finished": False}, {"progress": 99},
    {"save_path": "/data/Media"}, {"save_path": "/data/Other"}])
def test_each_condition_alone_keeps_the_torrent(env, over):
    lib, dl = env.movie("b.mkv", **over)
    assert env.run() == 0 and env.d.removed == [] and dl.exists()


def test_a_pack_with_one_foreign_video_stays(env, tmp_path):
    lib, dl = env.movie("c.mkv")
    extra = tmp_path / "disk1/data/Downloads/other.mkv"
    extra.write_bytes(b"y" * 100)
    t = env.d.listed["h-c.mkv"]
    t["files"].append({"path": "other.mkv", "size": 100})
    assert env.run() == 0 and env.d.removed == []


def test_a_sample_by_size_is_not_looked_at(env, tmp_path):
    lib, dl = env.movie("d.mkv")
    (tmp_path / "disk1/data/Downloads/sample.mkv").write_bytes(b"s")
    env.d.listed["h-d.mkv"]["files"].append({"path": "sample.mkv", "size": 1})
    assert env.run() == 1


def test_the_inode_decides_not_the_size(env):
    lib, dl = env.movie("e.mkv", link=False)  # same size, own inode: not the library file
    assert env.run() == 0 and env.d.removed == []


def test_a_library_file_with_one_name_is_not_a_match(env):
    lib, dl = env.movie("f.mkv")
    os.unlink(dl)
    env.d.listed["h-f.mkv"]["_paths"] = []
    assert env.run() == 0


def test_a_file_that_may_not_be_offloaded_keeps_its_torrent(env):
    env.movie("g.mkv")
    assert so.run_once(env.cfg, env.db, lambda r: False, env.d, lambda *a, **k: None, threading.Event(), sleep=lambda s: None) == 0


def test_a_changed_library_file_stops_the_feature(env):
    lib, _ = env.movie("h.mkv")
    lib2, _ = env.movie("i.mkv")
    env.d.on_remove = lambda: os.truncate(lib, 5) or os.truncate(lib2, 5)
    env.run()
    assert len(env.d.removed) == 1 and env.alerts and st.kv_get(env.db, so.FLAG)
    assert env.run() == 0 and len(env.d.removed) == 1  # off for good


def test_deluge_down_or_odd_does_nothing(env):
    env.movie("j.mkv")
    env.d.down = True
    assert env.run() == 0 and env.d.removed == []
    env.d.down = False
    so.MIN_LISTED = 5
    assert env.run() == 0 and env.d.removed == []


def test_at_most_ten_a_pass(env):
    for n in range(13):
        env.movie(f"m{n}.mkv")
    assert env.run() == 10


def test_the_top_uploaders_stay(env, monkeypatch):
    monkeypatch.setattr(so, "KEEP_TOP", 1)
    env.movie("k.mkv", total_uploaded=900)
    env.movie("l.mkv", total_uploaded=5)
    assert env.run() == 1 and env.d.removed == ["h-l.mkv"]


def test_the_rows_and_library_files_are_read_again_right_before_a_removal(env):
    env.movie("n.mkv")
    env.d.listed["h-n.mkv"]["_hook"] = True
    real = env.d._call

    def call(m, *a):
        if a and a[0].get("id"):  # the second look, one torrent
            env.db.execute("UPDATE files SET state='offloading' WHERE id='n.mkv'")
            env.db.commit()
        return real(m, *a)

    env.d._call = call
    assert env.run() == 0 and env.d.removed == []


def test_a_library_file_that_lost_its_second_name_before_the_removal_stays(env):
    lib, dl = env.movie("o.mkv")
    real = env.d._call

    def call(m, *a):
        if a and a[0].get("id"):
            os.unlink(dl)  # the library file now has one name; the torrent's file is gone
        return real(m, *a)

    env.d._call = call
    assert env.run() == 0 and env.d.removed == []


def test_a_path_on_two_disks_is_not_judged(env, tmp_path):
    lib, dl = env.movie("p.mkv")
    (tmp_path / "disk2/data/Downloads/p.mkv").write_bytes(b"x" * 100)
    assert env.run() == 0 and env.d.removed == []


def test_a_downloads_path_through_a_symlink_or_outside_downloads_stays(env, tmp_path, monkeypatch):
    lib, dl = env.movie("q.mkv")
    assert env.run() == 1
    real = tmp_path / "disk1/data/Downloads/real"
    real.mkdir()
    lib, dl = env.movie("r.mkv")
    os.rename(dl, real / "r.mkv")
    os.symlink(real, tmp_path / "disk1/data/Downloads/lnk")
    env.d.listed["h-r.mkv"]["files"][0]["path"] = "lnk/r.mkv"
    env.d.listed["h-r.mkv"]["_paths"] = [str(real / "r.mkv")]
    assert env.run() == 0
    os.rename(real / "r.mkv", dl)
    env.d.listed["h-r.mkv"]["files"][0]["path"] = "r.mkv"
    monkeypatch.setattr(so, "DL_ROOT", re.compile("/nowhere/"))
    assert env.run() == 0


def test_a_cross_seeded_file_stays(env):
    lib, dl = env.movie("s.mkv")
    env.d.listed["h-other"] = dict(env.d.listed["h-s.mkv"], label="", seeding_time=0, files=[{"path": "s.mkv", "size": 100}])
    assert env.run() == 0 and env.d.removed == []
    env.d.listed["h-other"]["files"] = [{"path": "t.mkv", "size": 100}]
    os.link(lib, lib.parent.parent / "Downloads" / "t.mkv")  # the same inode under another name
    assert env.run() == 0 and env.d.removed == []


def test_only_files_the_runner_wants_to_offload_go(env):
    env.movie("u.mkv")
    assert env.run(two=set()) == 0 and env.d.removed == []
    two = {"u.mkv"}
    assert env.run(two=two) == 1 and not two


def test_a_small_video_that_is_not_a_library_file_keeps_the_torrent(env, tmp_path):
    env.movie("v.mkv")
    (tmp_path / "disk1/data/Downloads/extra.mkv").write_bytes(b"e")
    env.d.listed["h-v.mkv"]["files"].append({"path": "extra.mkv", "size": 1})
    assert env.run() == 0
    env.d.listed["h-v.mkv"]["files"][1]["path"] = "readme.txt"
    assert env.run() == 1


def test_a_library_file_on_the_second_disk_is_found(env, tmp_path):
    lib = tmp_path / "disk2/data/Media/w.mkv"
    lib.write_bytes(b"x" * 100)
    dl = tmp_path / "disk2/data/Downloads/w.mkv"
    os.link(lib, dl)
    st.upsert(env.db, {"id": "w", "lib_path": "/data/Media/w.mkv", "size": 100, "state": "whole"})
    env.d.listed["h-w"] = {"label": "radarr", "save_path": "/data/Downloads", "progress": 100, "is_finished": True,
                           "seeding_time": 30 * DAYS, "files": [{"path": "w.mkv", "size": 100}], "_paths": [str(dl)]}
    assert env.run() == 1
