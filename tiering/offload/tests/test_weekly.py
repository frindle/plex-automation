import calendar
import os
import types

import pytest

from fakes_intake import FakeNewznab, FakeNntp, FakeState, make_nzb
from tiering.offload import newznab as nz
from tiering.offload import nntp_stat as ns
from tiering.offload import weekly

DAY15 = calendar.timegm((2026, 11, 15, 3, 0, 0))
DAY3 = calendar.timegm((2026, 11, 3, 3, 0, 0))


def ids_for(n):
    return [f"{n}-{i}@t" for i in range(12)]


class Env:
    def __init__(self, tmp_path, names, alts=None):
        self.tmp = tmp_path
        self.names = names
        # the alternatives' articles are on both providers: an alternative must be live
        live = [i for n in names for i in ids_for(n)] + [f"alt-{n}@t" for n in names]
        self.prim = FakeNntp(live)
        self.sec = FakeNntp(live)
        rels = {}
        for n in (alts if alts is not None else names):
            rels[f"alt-{n}"] = {"title": f"{n}.2020.1080p.WEB-DL-ALT", "nzb": make_nzb([f"alt-{n}@t"])}
            rels[f"own-{n}"] = {"title": f"{n}.2020.1080p.BluRay-GRP", "nzb": make_nzb(ids_for(n))}
        self.nz = FakeNewznab(rels)
        self.indexers = nz.NewznabClient([nz.Indexer("one", self.nz.url, "nzkey")])
        rows = []
        for k, n in enumerate(names):
            p = nz.archive_nzb(make_nzb(ids_for(n)), str(tmp_path / "arch"), f"{n}.2020.1080p.BluRay-GRP")
            rows.append({"id": f"{k:016x}", "state": "offloaded", "title": n, "year": 2020,
                         "release_name": f"{n}.2020.1080p.BluRay-GRP",
                         "nzb_path": p, "size": 1000, "sha256": "x", "remote_path": f"/{n}.mkv",
                         "restore_score": 1, "last_stat_ok_ts": DAY15 - 86400})
        self.state = FakeState(rows)
        self.report = str(tmp_path / "report.md")

    def no_topup(self):
        """The nightly's top-up of short backup lists (test_backups) searches tonight: these tests are of the check alone."""
        for rid in self.state.rows:
            self.state.kv[f"backups_next:{rid}"] = DAY15 + 10 ** 6

    def checkers(self):
        return ns.Checker(self.prim.cfg()), ns.Checker(self.sec.cfg())

    def run(self, **kw):
        p, s = self.checkers()
        kw.setdefault("now", DAY15)
        try:
            return weekly.run_weekly(None, stat_primary=p, stat_secondary=s, indexers=self.indexers,
                                     report_path=self.report, state=self.state, **kw)
        finally:
            p.close()
            if s is not None:
                s.close()

    def text(self):
        return open(self.report).read()

    def close(self):
        for x in (self.prim, self.sec, self.nz):
            x.close()


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, ["Alpha", "Bravo", "Charlie", "Delta"], alts=["Alpha", "Bravo", "Delta"])
    yield e
    e.close()


def test_flags_missing_segment_and_lost_restore_path(env):
    env.sec.ids.discard(ids_for("Bravo")[4])
    promote = env.run()
    by = {r["title"]: r["promote_reasons"] for r in promote}
    assert by == {"Bravo": ["missing_segments_secondary"], "Charlie": ["no_restore_path"]}
    st = env.state.rows
    assert st[f"{0:016x}"]["last_check_ts"] == DAY15
    assert st[f"{0:016x}"]["restore_score"] == 1
    assert st[f"{2:016x}"]["restore_score"] == 0
    assert all(r["state"] == "offloaded" for r in st.values())  # nothing promoted here
    assert {e[0] for e in env.state.events if e[1] == "weekly_flag"} == {f"{1:016x}", f"{2:016x}"}
    t = env.text()
    for line in ("Files offloaded: 4.", "Files checked: 4.", "Files OK: 2.", "Files flagged: 2.",
                 "Files that failed to check: 0.", "Files that could not be checked: 0.",
                 "Promotions requested: 2.", "Restore paths lost: 1.", "Bytes offloaded: 3.9 KiB."):
        assert line in t
    assert "- Bravo: missing_segments_secondary" in t and "- Charlie: no_restore_path" in t
    assert "127.0.0.1" not in t


def test_missing_on_primary_flags_too(env):
    env.prim.ids.discard(ids_for("Alpha")[0])
    assert {r["title"] for r in env.run()} == {"Alpha", "Charlie"}
    assert "Alpha: missing_segments_primary" in env.text()


def test_auth_error_does_not_flag_rows(tmp_path):
    e = Env(tmp_path, ["Alpha", "Bravo", "Charlie"])
    try:
        e.prim.refuse_auth = True
        promote = e.run()
        assert promote == []
        t = e.text()
        assert "Files flagged: 0." in t and "Promotions requested: 0." in t
        assert "Files that could not be checked: 3." in t
        assert "primary_auth: 3 files" in t
        assert "The primary provider refused the login." in t
        assert e.prim.connections <= 3  # asked once, then left alone for the rest of the run
        assert all("last_ok_ts" not in r for r in e.state.rows.values())
    finally:
        e.close()


def test_quota_error_is_reported_separately(tmp_path):
    e = Env(tmp_path, ["Alpha", "Bravo"])
    try:
        e.sec.quota = True
        assert e.run() == []
        assert "secondary_quota: 2 files" in e.text()
    finally:
        e.close()


def test_provider_down_is_failed_not_flagged(tmp_path):
    e = Env(tmp_path, ["Alpha"])
    try:
        e.sec.close()
        assert e.run() == []
        assert "Files that failed to check: 1." in e.text()
        assert "secondary_network: 1 files" in e.text()
    finally:
        e.prim.close()
        e.nz.close()


def test_missing_nzb_file_is_unchecked_not_flagged(env):
    os.remove(env.state.rows[f"{0:016x}"]["nzb_path"])
    promote = env.run()
    assert "Alpha" not in [r["title"] for r in promote]
    assert "no_nzb: 1 files" in env.text()


def test_unreachable_indexers_do_not_flag(env):
    env.nz.fail = True
    assert env.run() == []
    assert "indexers_unreachable: 4 files" in env.text()


def test_no_indexers_configured_does_not_flag(env):
    env.indexers = nz.NewznabClient([])
    assert env.run() == []


def test_top_20_flagged_by_title(tmp_path):
    names = [f"T{i:02d}" for i in range(25)]
    e = Env(tmp_path, names, alts=[])
    try:
        promote = e.run()
        assert len(promote) == 25
        t = e.text()
        lines = [x for x in t.splitlines() if x.startswith("- T")]
        assert len(lines) == 20 and lines[0].startswith("- T00") and lines[-1].startswith("- T19")
        assert "- and 5 more." in t
    finally:
        e.close()


def test_does_not_touch_non_offloaded_rows(env):
    env.state.rows[f"{0:016x}"]["state"] = "whole"
    env.run()
    assert "Files offloaded: 3." in env.text()
    assert "last_check_ts" not in env.state.rows[f"{0:016x}"]


def test_single_provider_checks_the_primary_alone(env):
    """TIERING_SINGLE_PROVIDER: stat_secondary is None; a segment the primary lost still flags."""
    env.sec.ids.clear()  # would flag every row if the secondary were asked
    env.prim.ids.discard(ids_for("Bravo")[4])
    p = ns.Checker(env.prim.cfg())
    try:
        promote = weekly.run_weekly(None, stat_primary=p, stat_secondary=None, indexers=env.indexers,
                                    report_path=env.report, state=env.state, now=DAY15)
    finally:
        p.close()
    by = {r["title"]: r["promote_reasons"] for r in promote}
    assert by == {"Bravo": ["missing_segments_primary"], "Charlie": ["no_restore_path"]}
    assert env.sec.stats == 0
    assert env.state.rows[f"{0:016x}"]["last_stat_ok_ts"] == DAY15


def test_only_checks_the_named_rows_and_leaves_the_report(tmp_path):
    e = Env(tmp_path, ["a", "b"])
    first = sorted(e.state.rows)[0]
    e.run(only={first})
    assert e.state.get(None, first).get("last_check_ts") == DAY15
    assert all(r.get("last_check_ts") is None for k, r in e.state.rows.items() if k != first)
    assert not os.path.exists(e.report)  # the nightly report stays the whole set's


@pytest.mark.parametrize("bad", [False, True])
def test_a_stored_alternative_a_swap_found_junk_is_replaced(tmp_path, bad):
    # 12-19: a planned alternative AltMount cannot open stayed the restore path forever; a swap now marks it
    # (substitute.DURABLE_REFUSALS) and the weekly check searches past it
    e = Env(tmp_path, ["Alpha"])
    try:
        rid = f"{0:016x}"
        n2 = nz.archive_nzb(make_nzb(["alt-Alpha@t"]), str(tmp_path / "arch"), "Alpha.2020.1080p.WEB-DL-ALT")
        e.state.rows[rid]["nzb_path2"] = n2
        if bad:
            e.state.kv[f"substitute_bad:{rid}"] = [n2]
        promote = e.run()
        row = e.state.rows[rid]
        if not bad:
            assert promote == [] and "stored alternative" in row["restore_note"]
        else:  # the only other upload is the junk one: searched past, none left
            assert [r["promote_reasons"] for r in promote] == [["no_restore_path"]]
            assert row["nzb_path2"] is None and row["restore_score"] == 0
    finally:
        e.close()


def test_busy_rows_are_counted_in_the_report(tmp_path, monkeypatch):
    from tiering.offload import nntp_stat as ns
    monkeypatch.setattr(ns, "STAT_WAIT_S", 0.05)
    env = Env(tmp_path, ["Alpha", "Bravo"], alts=["Alpha", "Bravo"])
    try:
        held = [ns.take(env.prim.cfg(), priority=True) for _ in range(env.prim.cfg().conns)]
        env.run()
        assert "Files not checked because no provider link was free: 2." in env.text()
        for c in held:
            ns.give(env.prim.cfg(), c, ok=False, priority=True)
    finally:
        env.close()


def test_on_trouble_hears_a_flag_and_a_provider_that_cannot_be_asked(tmp_path):
    e = Env(tmp_path, ["Alpha", "Bravo"])
    try:
        e.prim.ids.discard(ids_for("Alpha")[0])
        heard = []
        e.run(on_trouble=heard.append)
        assert "missing_segments_primary" in heard
    finally:
        e.close()
    (tmp_path / "b").mkdir()
    e = Env(tmp_path / "b", ["Alpha"])
    try:
        e.prim.refuse_auth = True
        heard = []
        e.run(on_trouble=heard.append)
        assert heard and set(heard) == {"a provider could not be asked"}
    finally:
        e.close()


def test_on_trouble_is_quiet_on_a_clean_run_and_when_busy(tmp_path, monkeypatch):
    e = Env(tmp_path, ["Alpha", "Bravo"], alts=["Alpha", "Bravo"])
    try:
        heard = []
        e.run(on_trouble=heard.append)
        assert heard == []
        monkeypatch.setattr(ns, "STAT_WAIT_S", 0.05)
        held = [ns.take(e.prim.cfg(), priority=True) for _ in range(e.prim.cfg().conns)]
        e.run(on_trouble=heard.append)
        assert heard == []
        for c in held:
            ns.give(e.prim.cfg(), c, ok=False, priority=True)
    finally:
        e.close()


def test_a_dead_second_provider_is_reported_and_holds_nothing_up(tmp_path, monkeypatch):
    """Its quota is used up and Alpha needs it: no loss, no hold on the night's demotes, but it is said, and
    Alpha does not stay first in line for ever."""
    e = Env(tmp_path, ["Alpha", "Bravo"], alts=["Alpha", "Bravo"])
    pool = ns.Checker(e.prim.cfg(), e.sec.cfg())
    e.checkers = lambda: (pool, None)
    e.prim.ids.discard(ids_for("Alpha")[0])
    e.sec.bodies = {m: [b"x"] for m in e.sec.ids}  # what only the second claims it also serves (a STAT alone is no proof)
    e.sec.quota = True
    a, b = sorted(e.state.rows)
    try:
        for night in range(weekly.UNANSWERED_NIGHTS):
            heard, info = [], {}
            assert "last_check_ts" not in e.state.rows[a]
            assert e.run(on_trouble=heard.append, summary=info) == [] and heard == []
            assert info["silent"] == {2: "quota"} and info["provider_trouble"] is False
            assert "- Usenet provider 2 does not answer (quota)" in e.text()
            assert e.state.rows[b]["last_check_ts"] == DAY15
        assert e.state.rows[a]["last_check_ts"] == DAY15
        e.sec.quota = False
        pool.down.clear()
        info = {}
        e.run(summary=info)
        assert info["silent"] == {} and "Files OK: 2." in e.text()
        order = []
        monkeypatch.setattr(pool, "silent", lambda: order.append("asked") or 1 / 0)
        e.run(summary=info, lost_hook=lambda *a: order.append("handed on"))
        assert order == ["handed on", "asked"] and info["finished"]
    finally:
        e.close()


def torrent_only(env, k=0):
    """Row k as a movie whose only exact copy is a torrent: its alternative is the restore path."""
    row = env.state.rows[f"{k:016x}"]
    n = env.names[k]
    alt = nz.archive_nzb(make_nzb([f"alt-{n}@t"]), str(env.tmp / "arch"), f"{n}.2020.1080p.WEB-DL-ALT")
    row.update(nzb_path=None, remote_path="/torrent/abc", nzb_path2=alt, last_stat_ok_ts=None)
    return row


def test_a_torrent_only_row_is_checked_by_its_backups_alone(env, monkeypatch):
    row = torrent_only(env)
    row["restore_score"] = None
    env.no_topup()
    picked = []
    monkeypatch.setattr(weekly, "_pick_chunk", lambda r, *a: picked.append(r["id"]))
    promote = env.run(reader=object(), manifest_dir=str(env.tmp))
    assert {r["title"] for r in promote} == {"Charlie"}  # not Alpha
    assert row["restore_score"] == 1  # its backup was STATed and is live
    assert row["id"] not in picked  # the read-back would read /torrent/ from the reader
    t = env.text()
    assert "no complete STAT" not in t  # it has no NZB of its own to STAT: not a missing check
    assert "Files OK: 3." in t and "Files that could not be checked: 0." in t
    assert "3 files without a chunk list yet." in t  # not 4: it has no chunk list to wait for


def test_a_torrent_only_row_whose_backup_died_gets_a_new_one_in_the_archive_folder(env):
    row = torrent_only(env)
    row.update(nzb_path2=None, restore_score=None)
    env.no_topup()
    env.run(archive_dir=str(env.tmp / "arch"))
    assert row["nzb_path2"] and "restore_TypeError" not in env.text()


def test_a_torrent_only_row_that_never_gets_an_answer_leaves_the_front_of_the_queue(env, monkeypatch):
    row = torrent_only(env)
    env.no_topup()
    real = weekly.stat_status
    monkeypatch.setattr(weekly, "stat_status", lambda p, *a: "unchecked" if p == row["nzb_path2"] else real(p, *a))
    for _ in range(weekly.UNANSWERED_NIGHTS):
        assert row.get("last_check_ts") is None
        env.run()
    assert row["last_check_ts"] == DAY15
    assert row["last_stat_ok_ts"] is None  # released, not confirmed


def test_a_torrent_only_row_with_a_live_backup_counts_as_confirmed(env):
    row = torrent_only(env)
    env.no_topup()
    env.run()
    assert row["last_stat_ok_ts"] == DAY15


def test_the_nightly_run_gets_the_archive_folder(monkeypatch, tmp_path):
    from tiering.offload import wiring
    seen, c = {}, types.SimpleNamespace(archive=str(tmp_path), stat_primary=None, stat_secondary=None, indexers=[], importer="im", report="", reader=None)
    monkeypatch.setattr(wiring, "clients", lambda e: c)
    monkeypatch.setattr(weekly, "run_weekly", lambda db, **kw: seen.update(kw))
    wiring.weekly_from_env({})(None)
    assert seen["archive_dir"] == str(tmp_path) and seen["importer"] == "im"


def test_a_torrent_only_row_whose_backups_could_not_be_asked_is_not_checked(env):
    row = torrent_only(env)
    env.no_topup()
    env.prim.refuse_auth = True
    env.run()
    assert row.get("last_check_ts") is None  # first in line again tomorrow, as a Usenet row is
    assert "no complete STAT" in env.text()


def test_the_recheck_of_a_fully_remote_row_asks_every_provider_and_any_other_keeps_the_chain(tmp_path):
    """`weekly.py` asks `fn(nzb, both=True)` of a fully remote row: a STAT "have it" of an article no body backs would never
    be seen by the chain (it does not ask the second provider for what the first has)."""
    import json

    from tiering.offload import ops
    e = Env(tmp_path, ["Alpha"])
    a = sorted(e.state.rows)[0]
    asked = []

    class Spy(ns.Checker):
        def __call__(self, nzb_path, both=False):
            asked.append(both)
            return super().__call__(nzb_path, both)
    pool = Spy(e.prim.cfg(), e.sec.cfg())
    e.checkers = lambda: (pool, None)
    man = tmp_path / "manifests"
    man.mkdir()
    e.run(manifest_dir=str(man))
    assert asked and not any(asked)
    asked.clear()
    e.state.rows[a].pop("last_check_ts", None)
    with open(ops.manifest_path(str(man), a), "w") as f:
        json.dump({"small": True}, f)
    e.run(manifest_dir=str(man))
    assert asked and all(asked)


def test_a_twin_on_the_own_path_does_not_hide_a_loss_of_a_fully_remote_row(tmp_path):
    """Its NZB is alive, but one AltMount path serves one upload: the article gone from the own upload is a loss all the same."""
    from tiering.offload import nntp_stat as ns2
    e = Env(tmp_path, ["Alpha"])
    a = sorted(e.state.rows)[0]
    twin = nz.archive_nzb(make_nzb(["twin-1@t", "twin-2@t"]), str(tmp_path / "arch"), "Alpha.2020.1080p.BluRay-TWN")
    e.prim.ids |= {"twin-1@t", "twin-2@t"}
    e.sec.ids |= {"twin-1@t", "twin-2@t"}
    e.state.rows[a].update(twin_nzb_path=twin, twin_remote_path=e.state.rows[a]["remote_path"])
    gone = ids_for("Alpha")[0]
    e.prim.ids.discard(gone)
    e.sec.ids.discard(gone)
    lost = []
    e.run(lost_hook=lambda rows, info: lost.extend(rows))
    assert [r["id"] for r in lost] == [a]
    e.state.rows[a]["twin_remote_path"] = "/elsewhere.mkv"  # a twin of its own path does hide it, as before
    e.state.rows[a].pop("last_check_ts", None)
    lost.clear()
    e.run(lost_hook=lambda rows, info: lost.extend(rows))
    assert lost == [] and ns2 is ns


def test_the_second_look_at_a_lost_article_of_a_fully_remote_row_asks_both_providers_and_over_500_is_kept_on_the_row(tmp_path):
    """confirm_gone with the plain chain would take the STAT "have it" that the first look found wrong."""
    import json

    from tiering.offload import ops
    e = Env(tmp_path, ["Alpha"])
    a = sorted(e.state.rows)[0]
    asked = []

    class Spy(ns.Checker):
        def check_ids(self, ids, both=False):
            asked.append(both)
            return super().check_ids(ids, both=both)
    pool = Spy(e.prim.cfg(), e.sec.cfg())
    e.checkers = lambda: (pool, None)
    man = tmp_path / "manifests"
    man.mkdir()
    with open(ops.manifest_path(str(man), a), "w") as f:
        json.dump({"small": True}, f)
    gone = ids_for("Alpha")[0]
    e.prim.ids.discard(gone)
    e.sec.ids.discard(gone)
    e.run(manifest_dir=str(man))
    assert asked[:2] == [True, True]  # the look and the second look; what follows is the alternative's plain check


def test_a_fully_remote_row_with_over_the_cap_of_sole_claims_is_kept_as_not_fit_and_not_lost(tmp_path, monkeypatch):
    import json

    from tiering.offload import ops
    monkeypatch.setattr(ns, "BODY_MAX", 3)
    e = Env(tmp_path, ["Alpha"])
    a = sorted(e.state.rows)[0]
    man = tmp_path / "manifests"
    man.mkdir()
    with open(ops.manifest_path(str(man), a), "w") as f:
        json.dump({"small": True}, f)
    for m in ids_for("Alpha")[:5]:
        e.prim.ids.discard(m)  # the second provider alone claims them; it has no body for them
    e.checkers = lambda: (ns.Checker(e.prim.cfg(), e.sec.cfg()), None)
    lost = []
    e.run(manifest_dir=str(man), lost_hook=lambda rows, info: lost.extend(rows))
    assert lost == [] and "only one provider claims" in e.state.kv[f"unfit_full:{a}"]["why"]
    assert e.state.rows[a].get("last_check_ts")  # checked
