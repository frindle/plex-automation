"""Share path -> disk path mapping, and the ops that use it (Path namespaces)."""
import os

import pytest

from tiering.offload import ops, paths
from tiering.offload import state as st
from tiering.offload.tests.test_ops import ID, Env

SHARE = "/share/Movies"
NAME = "Movie (2020).mkv"


def test_parse_orders_longest_first_and_keeps_both_disks():
    p = paths.parse_path_map("/s=/d1, /s/Movies=/d1/M ,/s/Movies=/d2/M,,")
    assert p == [("/s/Movies", "/d1/M"), ("/s/Movies", "/d2/M"), ("/s", "/d1")]
    assert paths.parse_path_map("") == [] and paths.parse_path_map(None) == []
    with pytest.raises(ValueError):
        paths.parse_path_map("/a")
    with pytest.raises(ValueError):
        paths.parse_path_map("/a=")


def test_disk_paths_only_existing_count():
    pairs = paths.parse_path_map("/s=/d1,/s=/d2")
    have = {"/d2/M/a.mkv"}
    ex = have.__contains__
    assert paths.disk_paths("/s/M/a.mkv", pairs, ex) == ["/d2/M/a.mkv"]
    have.add("/d1/M/a.mkv")
    assert paths.disk_paths("/s/M/a.mkv", pairs, ex) == ["/d1/M/a.mkv", "/d2/M/a.mkv"]
    assert paths.disk_paths("/s/M/none.mkv", pairs, ex) == []
    assert paths.disk_paths("/other/a.mkv", pairs, ex) == []
    # already a disk path: kept as is, when it exists
    assert paths.disk_paths("/d1/M/a.mkv", pairs, ex) == ["/d1/M/a.mkv"]
    assert paths.disk_paths("/d1/M/zz.mkv", pairs, ex) == []
    # "/sx" is not under "/s"
    assert paths.disk_paths("/sx/M/a.mkv", pairs, lambda p: True) == []


def test_disk_paths_longest_prefix_wins():
    pairs = paths.parse_path_map("/s=/d1,/s/Movies=/d2/Mov")
    ex = {"/d2/Mov/a.mkv", "/d1/Movies/a.mkv"}.__contains__
    assert paths.disk_paths("/s/Movies/a.mkv", pairs, ex) == ["/d2/Mov/a.mkv"]
    # the longer prefix has no file: fall back to the shorter one
    assert paths.disk_paths("/s/Movies/b.mkv", pairs, {"/d1/Movies/b.mkv"}.__contains__) == [
        "/d1/Movies/b.mkv"]


class Two:
    """Two fake disks under tmp that share one share prefix."""

    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        self.d1 = os.path.dirname(self.env.lib)  # <tmp>/lib is disk 1
        self.d2 = str(tmp_path / "lib2")
        os.mkdir(self.d2)
        self.share = f"{SHARE}/{NAME}"
        self.map = f"{SHARE}={self.d1},{SHARE}={self.d2}"
        self.env.row = {**self.env.row, "lib_path": self.share}
        st.upsert(self.env.db, {"id": ID, "lib_path": self.share})

    def move(self, to):
        new = os.path.join(to, NAME)
        os.rename(self.env.lib, new)
        self.env.lib = new

    def offload(self, **kw):
        return self.env.offload(path_map=self.map, **kw)

    def promote(self, **kw):
        return self.env.promote(path_map=self.map, **kw)


def test_offload_on_one_disk_keeps_share_path_in_db(tmp_path):
    t = Two(tmp_path)
    assert t.offload().ok
    assert os.path.islink(t.env.lib)
    assert st.get(t.env.db, ID)["lib_path"] == t.share  # never the disk path
    assert t.promote().ok
    assert st.get(t.env.db, ID)["lib_path"] == t.share
    assert t.env.read_lib() == t.env.data


def test_db_share_path_wins_over_callers_disk_path(tmp_path):
    t = Two(tmp_path)
    t.env.row = {**t.env.row, "lib_path": t.env.lib}  # a caller handing the disk path
    assert t.offload().ok
    assert st.get(t.env.db, ID)["lib_path"] == t.share


def test_duplicate_on_both_disks_refuses(tmp_path):
    t = Two(tmp_path)
    with open(os.path.join(t.d2, NAME), "wb") as f:
        f.write(b"x" * 1024)
    r = t.offload()
    assert not r.ok and "2 disk paths" in r.reason
    assert not os.path.lexists(t.env.stub) and not os.path.islink(t.env.lib)
    assert st.get(t.env.db, ID)["state"] == "whole"


def test_duplicate_refuses_promote_too(tmp_path):
    t = Two(tmp_path)
    assert t.offload().ok
    os.symlink("/nowhere", os.path.join(t.d2, NAME))  # even a stray link counts
    r = t.promote()
    assert not r.ok and "2 disk paths" in r.reason
    assert st.get(t.env.db, ID)["state"] == "offloaded"


def test_file_not_on_any_disk_refuses(tmp_path):
    t = Two(tmp_path)
    os.unlink(t.env.lib)
    r = t.offload()
    assert not r.ok and "0 disk paths" in r.reason


def test_whole_file_moved_between_disks_between_runs_still_resolves(tmp_path):
    t = Two(tmp_path)
    assert t.offload(apply=False).ok  # dry run resolves on disk 1
    t.move(t.d2)
    assert t.offload().ok  # now resolved on disk 2
    assert os.path.islink(t.env.lib) and t.env.lib.startswith(t.d2)
    assert st.get(t.env.db, ID)["lib_path"] == t.share


def test_offloaded_link_moved_between_disks_promotes(tmp_path):
    t = Two(tmp_path)
    assert t.offload().ok
    t.move(t.d2)  # the symlink L moves with its directory entry
    assert t.promote().ok
    assert t.env.read_lib() == t.env.data and not os.path.islink(t.env.lib)


def test_no_map_uses_path_as_is(tmp_path, monkeypatch):
    monkeypatch.delenv("TIERING_PATH_MAP", raising=False)
    env = Env(tmp_path)
    assert env.offload().ok and env.promote().ok


def test_env_map_is_used(tmp_path, monkeypatch):
    t = Two(tmp_path)
    monkeypatch.setenv("TIERING_PATH_MAP", t.map)
    assert ops.offload(t.env.db, t.env.row, **t.env.kw(after_step=t.env.hook())).ok
    assert st.get(t.env.db, ID)["lib_path"] == t.share


def test_bad_map_refuses(tmp_path):
    env = Env(tmp_path)
    r = env.offload(path_map="nonsense")
    assert not r.ok and "TIERING_PATH_MAP" in r.reason


# ---- stub root picked from TIERFS_STUB_ROOTS by st_dev


def test_stub_root_picked_by_device(tmp_path, monkeypatch):
    env = Env(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    real = ops._dev
    monkeypatch.setattr(ops, "_dev", lambda p: -7 if str(p) == str(other) else real(p))
    monkeypatch.setenv("TIERFS_STUB_ROOTS", f"{other},{tmp_path / 'stubs'}")
    kw = env.kw()
    del kw["stub_root"]
    assert ops.offload(env.db, env.row, after_step=env.hook(), **kw).ok
    assert os.path.exists(env.stub)


def test_stub_root_none_or_several_refuse(tmp_path, monkeypatch):
    env = Env(tmp_path)
    kw = env.kw()
    del kw["stub_root"]
    monkeypatch.delenv("TIERFS_STUB_ROOTS", raising=False)
    r = ops.offload(env.db, env.row, **kw)
    assert not r.ok and "TIERFS_STUB_ROOTS" in r.reason
    extra = tmp_path / "stubs2"
    extra.mkdir()
    monkeypatch.setenv("TIERFS_STUB_ROOTS", f"{tmp_path / 'stubs'},{extra}")  # same disk twice
    r = ops.offload(env.db, env.row, **kw)
    assert not r.ok and "need exactly one" in r.reason
    real = ops._dev
    monkeypatch.setattr(ops, "_dev", lambda p: -1 if "stubs" in str(p) else real(p))
    r = ops.offload(env.db, env.row, **kw)  # none on L's disk
    assert not r.ok and "need exactly one" in r.reason
    assert not os.path.lexists(env.stub) and not os.path.islink(env.lib)


def test_given_stub_root_keeps_same_device_check(tmp_path, monkeypatch):
    env = Env(tmp_path)
    real = ops._dev
    monkeypatch.setattr(ops, "_dev", lambda p: -1 if "stubs" in str(p) else real(p))
    r = env.offload()
    assert not r.ok and "different filesystem" in r.reason


# ---- /mnt/disk* rule: a drive in the array is used without a setting

@pytest.fixture
def mnt(tmp_path, monkeypatch):
    """Fake /mnt: disk1, disk2, disk10 with the library; disk3 unmounted (empty folder); disks is no array disk."""
    for n in ("disk2", "disk10", "disk1", "disk3", "disks"):
        (tmp_path / n).mkdir()
    for n in ("disk1", "disk2", "disk10", "disks"):
        (tmp_path / n / "data" / "Media").mkdir(parents=True)
    monkeypatch.setattr(paths, "_mounted", lambda d: os.path.basename(d) != "disk3")
    return str(tmp_path)


def test_wildcard_path_map_numeric_order_disk10_and_no_disks_folder(mnt):
    got = paths.parse_path_map(f"/data={mnt}/disk*/data/Media")
    assert got == [("/data", f"{mnt}/disk{n}/data/Media") for n in (1, 2, 10)]


def test_wildcard_unmounted_drive_is_left_out_even_with_library_folder(mnt):
    os.makedirs(f"{mnt}/disk3/data/Media")  # made on the root file system under the mount point
    assert all("disk3" not in d for _s, d in paths.parse_path_map(f"/data={mnt}/disk*/data/Media"))


def test_wildcard_drive_without_library_folder_is_left_out(mnt):
    os.rmdir(f"{mnt}/disk2/data/Media")
    assert [d for _s, d in paths.parse_path_map(f"/data={mnt}/disk*/data/Media")] == [
        f"{mnt}/disk1/data/Media", f"{mnt}/disk10/data/Media"]


def test_wildcard_gate_map_star_on_the_disk_side(mnt):
    got = paths.parse_path_map(f"{mnt}/disk*/data/Media=/data/Media")
    # longest prefix first (disk10 before disk1): the gate looks a path up by prefix, order is moot
    assert sorted(got) == sorted((f"{mnt}/disk{n}/data/Media", "/data/Media") for n in (1, 2, 10))


def test_wildcard_that_finds_nothing_is_an_error_not_an_empty_list(mnt, tmp_path):
    with pytest.raises(ValueError, match="no mounted array disk"):
        paths.parse_path_map(f"/data={mnt}/disk*/nothing/here")
    with pytest.raises(ValueError):
        paths.stub_roots(f"{tmp_path}/nomnt/disk*/.stubs")
    with pytest.raises(ValueError):
        paths.parse_path_map("/data=/mnt/disk*x/data")


def test_stub_roots_wildcard_keeps_mounted_disks_and_explicit_entries(mnt):
    assert paths.stub_roots(f"/extra/.stubs, {mnt}/disk*/.stubs") == [
        "/extra/.stubs"] + [f"{mnt}/disk{n}/.stubs" for n in (1, 2, 10)]
    assert paths.stub_roots("") == []


def test_explicit_lists_are_unchanged_and_need_no_mount(mnt):
    assert paths.parse_path_map("/s=/gone/d1,/s=/gone/d2") == [("/s", "/gone/d1"), ("/s", "/gone/d2")]
    assert paths.stub_roots("/gone/d1/.stubs,/gone/d2/.stubs") == ["/gone/d1/.stubs", "/gone/d2/.stubs"]


def test_pick_stub_root_expands_each_call_and_refuses_bad_rule(mnt, monkeypatch):
    monkeypatch.setenv("TIERFS_STUB_ROOTS", f"{mnt}/disk*/.stubs")
    os.makedirs(f"{mnt}/disk2/.stubs")
    lib = f"{mnt}/disk2/data/Media/a.mkv"
    got, why = ops._pick_stub_root(lib, None)
    assert (got, why) == (f"{mnt}/disk2/.stubs", "")
    monkeypatch.setenv("TIERFS_STUB_ROOTS", f"{mnt}/nodisk/disk*/.stubs")
    got, why = ops._pick_stub_root(lib, None)
    assert got == "" and "bad TIERFS_STUB_ROOTS" in why


def test_runner_config_expands_once_makes_stubs_only_on_library_disks_and_fails_on_nothing(mnt, tmp_path, caplog):
    from tiering.offload import runner
    caplog.set_level("INFO")
    open(f"{mnt}/disk1/.stubs", "w").close()  # stands for a disk that refuses the folder: the others go on
    os.rmdir(f"{mnt}/disk10/data/Media")
    ev = tmp_path / "ev"
    ev.mkdir()
    env = {"TIERING_DB": "/x/t.db", "TIERING_APPLY": "1", "TIERFS_EVENTS": f"{ev}/e.jsonl", "TIERFS_MOUNT": "/m",
           "TIERFS_MANIFESTS": "/f", "TIERFS_STUB_ROOTS": f"{mnt}/disk*/.stubs",
           "TIERING_PATH_MAP": f"/data={mnt}/disk*/data/Media",
           "TIERING_GATE_PATH_MAP": f"{mnt}/disk*/data/Media=/data/Media"}
    cfg = runner.Config.from_env(env)
    assert [d for _s, d in cfg.path_map] == [f"{mnt}/disk1/data/Media", f"{mnt}/disk2/data/Media"]
    assert cfg.stub_roots == ",".join(f"{mnt}/disk{n}/.stubs" for n in (1, 2, 10))
    assert os.path.isdir(f"{mnt}/disk2/.stubs")
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("config:")]
    assert said == [f"config: no stub folder {mnt}/disk1/.stubs (FileExistsError)",
                    f"config: the disk rule found the library on {mnt}/disk1/data/Media, {mnt}/disk2/data/Media"]
    assert not os.path.exists(f"{mnt}/disk10/.stubs")  # no library there: nothing is written to it
    with pytest.raises(ValueError):
        runner.Config.from_env({**env, "TIERING_PATH_MAP": f"/data={mnt}/disk*/nowhere"})
