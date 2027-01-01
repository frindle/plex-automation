"""Soft size target of a replacement: our size + 5 GB. It changes the ORDER of the candidates and of
the stored backups; only a file that is whole, so still plays, never takes a release over it."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pytest  # noqa: E402
from fakes_intake import FakeNewznab, make_nzb  # noqa: E402
from test_substitute import _forget_lazy_imports, world  # noqa: E402,F401

from tiering.offload import newznab as nz  # noqa: E402
from tiering.offload import qualify as q  # noqa: E402

GB = 1_000_000_000
IDS = frozenset(f"s{i}@t" for i in range(40))
UHD = {"kind": "movie", "is4k": 1, "release_name": "Movie.2020.2160p.WEB-DL.H264-GRP", "title": "Movie",
       "year": 2020, "size": 18 * GB}
FHD = {**UHD, "is4k": 0, "release_name": "Movie.2020.1080p.BluRay.H264-GRP"}


def test_size_limit():
    assert q.size_limit(UHD) == 23 * GB
    assert q.size_limit({**UHD, "kind": "episode"}) == 23 * GB
    assert q.size_limit({**UHD, "size": None}) is None


def pick(row, *releases, fit=None):
    s = FakeNewznab({f"g{i}": {"title": t, "nzb": make_nzb([f"m{i}@t"]), "size": n}
                     for i, (t, n) in enumerate(releases)})
    try:
        return q.score_restore(row, nz.NewznabClient([nz.Indexer("one", s.url, "nzkey")]), IDS,
                               stop_at=1, fit=fit)["candidate"]["title"]
    finally:
        s.close()


@pytest.mark.parametrize("row", [UHD, FHD])
def test_a_movie_takes_a_bigger_copy_before_a_remux_and_a_worse_one_last(row):
    res = "2160p" if row is UHD else "1080p"
    remux, big, less = (f"Movie.2020.{res}.REMUX-AAA", 21 * GB), (f"Movie.2020.{res}.WEB-DL.H264-ZZZ", 60 * GB), \
        (f"Movie.2020.{res}.WEB-DL.H264-BBB", 6 * GB)
    assert pick(row, less, remux, big) == big[0]
    assert pick(row, less, remux) == remux[0]
    ours = {**row, "release_name": f"Movie.2020.{res}.REMUX-GRP"}
    assert pick(ours, big, remux) == remux[0]  # ours is one: the closest


@pytest.mark.parametrize("row", [UHD, FHD, {**FHD, "kind": "episode"}])
def test_a_release_over_the_limit_comes_after_one_under_it(row):
    res = "2160p" if row is UHD else "1080p"
    assert pick(row, (f"Movie.2020.{res}.REMUX-AAA", 80 * GB),
                (f"Movie.2020.{res}.WEB-DL.H264-ZZZ", 22 * GB)) == f"Movie.2020.{res}.WEB-DL.H264-ZZZ"


def test_a_live_rebuilds_source_keeps_its_order():
    assert pick(UHD, ("Movie.2020.2160p.WEB-DL.H264-AAA", 80 * GB), ("Movie.2020.2160p.WEB-DL.H264-ZZZ", 20 * GB),
                fit=q.Fit(donor=True)) == "Movie.2020.2160p.WEB-DL.H264-AAA"


def test_only_releases_over_the_limit_take_the_smallest():
    assert pick(UHD, ("Movie.2020.2160p.REMUX-AAA", 80 * GB),
                ("Movie.2020.2160p.REMUX-BBB", 60 * GB)) == "Movie.2020.2160p.REMUX-BBB"


@pytest.mark.parametrize("kind, second", [("movie", 2), ("episode", 0)])
def test_a_noticeably_smaller_picture_comes_after_one_that_keeps_it(kind, second):
    row = {**UHD, "kind": kind}
    small, kept, big = ("Movie.2020.2160p.WEB-DL.H264-AAA", 10 * GB), ("Movie.2020.2160p.WEB-DL.H264-ZZZ", 20 * GB), \
        ("Movie.2020.2160p.WEB-DL.H264-BBB", 80 * GB)
    assert pick(row, small, big, kept) == kept[0]
    assert pick(row, small, big) == (small, kept, big)[second][0]  # an episode's before one over the limit


def test_an_unknown_size_counts_as_under_the_limit():
    assert pick(UHD, ("Movie.2020.2160p.WEB-DL.H264-AAA", 0),
                ("Movie.2020.2160p.WEB-DL.H264-ZZZ", 19 * GB)) == "Movie.2020.2160p.WEB-DL.H264-AAA"
    assert pick({**UHD, "size": None}, ("Movie.2020.2160p.WEB-DL.H264-AAA", 80 * GB),
                ("Movie.2020.2160p.WEB-DL.H264-ZZZ", 60 * GB)) == "Movie.2020.2160p.WEB-DL.H264-AAA"


def test_a_season_pack_keeps_its_place():
    assert q.size_tier(type("R", (), {"size": 80 * GB})(), UHD, q.size_limit(UHD), pack=True) == (0, 0)


# the stored backups of a row (the harness of test_substitute: planned = plan.nzb)
def over_world(tmp_path, monkeypatch, bytes_=80 * GB, idle=True, found=b"n1,n2"):
    w = world(tmp_path, monkeypatch, found=found)
    w.row = {**w.row, "is4k": 1, "size": 18 * GB}
    w.st.kv_set(w.db, "backups:aaaaaaaaaaaaaaaa", {"list": [
        {"nzb": "plan.nzb", "hash": None, "seen": None, "proven": None,
         "diff": {"bytes": bytes_, "title": "Movie.2160p.Stored.Remux"}}]})
    w.deps.plex_idle = (lambda: True) if idle else None
    reads = w.deps.read_nzb
    w.reads = []
    w.deps.read_nzb = lambda p: (w.reads.append(p), reads(p))[1]
    return w


def test_a_stored_pick_over_the_limit_loses_to_a_search_result(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch)
    res = w.sub.choose(w.db, w.row, w.deps)
    assert res["ok"] and res["source"] == "unplanned" and len(w.scored) == 1
    assert {"p1", "p2"} <= w.scored[0]  # the search does not find the stored one again


def test_a_stored_pick_over_the_limit_is_used_when_the_search_finds_nothing(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch, found=None)
    res = w.sub.choose(w.db, w.row, w.deps)
    assert res["ok"] and res["source"] == "planned" and res["name"] == "Movie.2160p.Stored.Remux"


def test_an_unchecked_stored_pick_under_the_limit_is_not_passed_over_for_a_bigger_one(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch)
    w.nzbs["fit.nzb"], w.stat[b"f1,f2"] = b"f1,f2", "unchecked"
    w.st.kv_set(w.db, "backups:aaaaaaaaaaaaaaaa", {"list": [
        {"nzb": p, "hash": None, "seen": None, "proven": None, "diff": {"bytes": n}}
        for p, n in (("plan.nzb", 80 * GB), ("fit.nzb", 19 * GB))]})
    res = w.sub.choose(w.db, w.row, w.deps)
    assert not res["ok"] and res["unchecked"] and w.scored == [] and w.importer.calls == []


def _sized(gb):
    """A listing's NZB of `gb` GB, as media_bytes counts it."""
    return (f'<nzb><file subject="a.mkv"><segments><segment bytes="{gb * GB}" number="1">u{gb}@t</segment>'
            '</segments></file></nzb>').encode()


@pytest.mark.parametrize("asks", [True, False])
def test_a_backup_over_the_whole_days_limit_is_passed_over_unless_a_viewer_waits(tmp_path, monkeypatch, asks):
    w = over_world(tmp_path, monkeypatch, found=None, idle=asks)
    w.nzbs["fit.nzb"], w.stat[b"f1,f2"] = b"f1,f2", "ok"
    w.st.kv_set(w.db, "backups:aaaaaaaaaaaaaaaa", {"list": [
        {"nzb": p, "hash": None, "seen": None, "proven": None, "diff": {"bytes": n}}
        for p, n in (("plan.nzb", 120 * GB), ("fit.nzb", 30 * GB))]})
    w.deps.swap_day_bytes = 100 * GB
    assert w.sub._swap_size(w.db, w.row, w.deps) == 30 * GB  # the first one a day has room for
    res = w.sub.choose(w.db, w.row, w.deps)
    assert res["ok"] and res["path"] == ("fit.nzb" if asks else "plan.nzb")
    assert [x["why"] for x in res["rejected"]] == ([w.sub.OVER_DAY] if asks else []) and not w.sub.bad_releases(w.db, w.row["id"])
    assert w.sub.choose(w.db, w.row, w.deps, only="plan.nzb")["ok"]  # one named backup: its proof, no swap
    w.deps.swap_day_bytes = 20 * GB
    assert w.sub._swap_size(w.db, w.row, w.deps) == 30 * GB  # none fits: the smallest


@pytest.mark.parametrize("case, waits", [("lost", True), ("a whole file", False), ("a site is silent", False)])
def test_a_film_whose_only_living_copy_is_over_the_whole_days_limit_waits_for_it(tmp_path, monkeypatch, case, waits):
    """No miss with its cooldown, after which the arr would fetch: the runner notes it as too big, with the alert."""
    w = over_world(tmp_path, monkeypatch, found=b"n1,n2" if case == "a site is silent" else None)
    w.nzbs["fit.nzb"], w.stat[b"f1,f2"], w.stat[b"n1,n2"] = b"f1,f2", "missing", "unchecked"
    w.st.kv_set(w.db, "backups:aaaaaaaaaaaaaaaa", {"list": [
        {"nzb": p, "hash": None, "seen": None, "proven": None, "diff": {"bytes": n}}
        for p, n in (("plan.nzb", 120 * GB), ("fit.nzb", 30 * GB))]})
    w.deps.swap_day_bytes = 100 * GB
    if case == "a whole file":
        w.row["state"] = "whole"
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    put_off = w.st.kv_get(w.db, "substitute_defer:aaaaaaaaaaaaaaaa") or {}
    assert not r.ok and (r.reason == w.sub.READS_SPENT) is waits and (put_off.get("bytes", 0) > 100 * GB) is waits


@pytest.mark.parametrize("gb", [101, 99])
def test_a_search_result_over_the_whole_days_limit_is_not_imported(tmp_path, monkeypatch, gb):
    w = over_world(tmp_path, monkeypatch, bytes_=120 * GB, found=None)
    w.deps.swap_day_bytes, w.deps.probe, w.stat[_sized(gb)] = 100 * GB, lambda head: {}, "ok"
    for f in ("same_cut", "class_kept"):
        monkeypatch.setattr(w.sub, f, lambda *a, **k: None)

    def score(row, indexers, own, stop_at=1, verify=None, fit=None, max_gone=None):
        no = fit.accept(None, _sized(gb))
        return {"candidate": None if no else {"title": "New", "nzb": _sized(gb), "resolution": 2160}, "note": no}
    w.deps.score, w.deps.fit = score, q.Fit
    w.deps.ids_of = lambda raw: frozenset({"u"}) if raw.startswith(b"<") else frozenset(raw.decode().split(","))
    res = w.sub.choose(w.db, w.row, w.deps)
    assert res["ok"] is (gb == 99) and len(w.importer.calls) == (gb == 99)
    assert gb == 99 or w.sub.OVER_DAY in res["reason"]


def test_a_worse_backup_never_replaces_a_file_but_a_waiting_viewer_gets_it(tmp_path, monkeypatch):
    for idle in (True, False):
        (sub := tmp_path / str(idle)).mkdir()
        w = over_world(sub, monkeypatch, bytes_=8 * GB, idle=idle, found=None)
        res = w.sub.choose(w.db, w.row, w.deps)
        assert res["ok"] is not idle
        res = w.sub.choose(w.db, w.row, w.deps, only="plan.nzb")
        assert not res["ok"] and "smaller picture" in res["rejected"][0]["why"]


def test_a_remux_is_the_last_backup_unless_ours_is_one():
    from tiering.offload import backups as bk
    own = {"name": "Movie.2020.2160p.WEB-DL", "title": "Movie", "size": 18 * GB, "res": 2160, "cut": frozenset(), "lang": frozenset()}
    remux, web = (bk.new_entry(n, diff={"title": f"Movie.2020.2160p.{n}", "resolution": 2160, "bytes": b * GB})
                  for n, b in (("Remux", 19), ("WEB-DL.DV.HDR10.HEVC", 60)))
    assert bk._ranked([remux, web], own)[0] is web
    assert bk._ranked([remux, web], {**own, "name": "Movie.2020.2160p.Remux"})[0] is remux


@pytest.mark.parametrize("state,gb,ok", [("whole", 80, False), ("whole", 19, True), ("offloaded", 80, True), ("movie", 80, True)])
@pytest.mark.parametrize("apply", [True, False])
def test_an_episode_that_still_plays_never_takes_a_release_over_the_limit_a_movie_may(
        tmp_path, monkeypatch, state, gb, ok, apply):
    w = over_world(tmp_path, monkeypatch, found=None)  # the stored 80 GB one, and a search
    w.row = {**w.row, "state": "whole" if state == "movie" else state, "kind": "movie" if state == "movie" else "episode"}
    w.stat[_sized(gb)] = "ok"
    w.deps.probe = lambda head: {}  # live it is always set; the same cut here, only the size decides
    for f in ("same_cut", "class_kept"):
        monkeypatch.setattr(w.sub, f, lambda *a, **k: None)

    def score(row, indexers, own, stop_at=1, verify=None, fit=None, max_gone=None):
        assert max_gone == (w.sub.MAX_GONE_WHOLE if row["state"] == "whole" else None)  # a repair tries them all
        no = fit.accept(None, _sized(gb)) if fit and fit.accept else None
        return {"candidate": None if no else {"title": "New", "nzb": _sized(gb), "resolution": 2160}, "note": no}
    w.deps.score, w.deps.fit = score, q.Fit
    w.deps.ids_of = lambda raw: frozenset({"u"}) if raw.startswith(b"<") else frozenset(raw.decode().split(","))
    res = w.sub.choose(w.db, w.row, w.deps, apply=apply)
    assert res["ok"] is ok, res
    assert ok or (w.sub.OVER_LIMIT in res["reason"] and w.importer.calls == [])


def _sound(*spec):
    return {"audio": [lg for lg, _ in spec], "audio_tracks": [
        {"lang": lg, "codec": "eac3", "channels": 6, "lossless": False, "commentary": False, "objects": ob}
        for lg, ob in spec]}


@pytest.mark.parametrize("own,new,ok", [
    ([("eng", True)], [("eng", False)], False), ([("eng", True)], [("eng", True)], True),
    ([("eng", True)], [("fra", True), ("eng", False)], False), ([("eng", False)], [("eng", False)], True),
    ([("eng", True), ("fra", True)], [("eng", True), ("fra", False)], True),  # only English counts beside English
    ([(None, True)], [("eng", True)], True), ([("eng", True)], [(None, True)], True),
    ([("eng", True)], [(None, False)], False)])
def test_atmos_is_kept_in_the_language_that_has_it(tmp_path, monkeypatch, own, new, ok):
    w = over_world(tmp_path, monkeypatch)
    assert (w.sub.objects_kept(_sound(*own), _sound(*new)) is None) is ok


def test_a_slow_replacement_keeps_atmos_too(tmp_path, monkeypatch):
    from offload import slowpull
    w = over_world(tmp_path, monkeypatch)
    ours, plain = ({"duration_s": 7200.0, **_sound(("eng", ob))} for ob in (True, False))
    assert "Atmos" in slowpull.refusal(ours, plain, w.deps)
    assert slowpull.refusal(ours, ours, w.deps) is None and slowpull.refusal(plain, plain, w.deps) is None


@pytest.mark.parametrize("state,donor,ok", [("whole", False, False), ("offloaded", False, True), ("whole", True, True)])
def test_only_a_file_that_still_plays_insists_on_atmos(tmp_path, monkeypatch, state, donor, ok):
    w = over_world(tmp_path, monkeypatch, bytes_=19 * GB, found=None)
    w.row = {**w.row, "state": state}
    w.deps.probe, w.deps.donor = (lambda head: _sound(("eng", False))), donor
    monkeypatch.setattr(w.sub, "own_facts", lambda *a, **k: _sound(("eng", True)))
    for f in ("same_cut", "class_kept"):
        monkeypatch.setattr(w.sub, f, lambda *a, **k: None)
    res = w.sub.choose(w.db, w.row, w.deps)
    assert res["ok"] is ok and (ok or "Atmos" in str(res)), res


@pytest.mark.parametrize("stat", ["ok", "missing"])
def test_the_result_names_what_the_search_and_the_late_stored_pick_dropped(tmp_path, monkeypatch, stat):
    w = over_world(tmp_path, monkeypatch)
    w.stat[b"p1,p2"] = stat
    w.deps.score = lambda *a, **k: {"candidate": None, "note": "none left", "why": {"articles gone": 1},
                                    "rejected": [{"title": "Movie.X", "why": "articles gone"}]}
    res = w.sub.choose(w.db, w.row, w.deps)
    assert res["ok"] is (stat == "ok") and res["rejected"][0]["title"] == "Movie.X"
    assert res["why"] == {"articles gone": 1 if stat == "ok" else 2}
    assert stat == "ok" or res["reason"] == "no usable release found: none left"


def test_a_stored_pick_under_the_limit_wins_without_a_search(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch, bytes_=19 * GB)
    assert w.sub.choose(w.db, w.row, w.deps)["source"] == "planned" and w.scored == []


def test_a_waiting_viewer_keeps_the_stored_order(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch, idle=False)  # no plex_idle: a live rebuild
    assert w.sub.choose(w.db, w.row, w.deps)["source"] == "planned" and w.scored == []


def test_a_page_open_swap_keeps_the_stored_order(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch)
    w.deps.page_open = True
    assert w.sub.choose(w.db, w.row, w.deps)["source"] == "planned" and w.scored == []


def test_the_runner_marks_only_a_page_opens_swap(tmp_path, monkeypatch):
    from tiering.offload import altmount, runner, substitute, wiring
    monkeypatch.delenv("TIERING_QUALIFY_FACTORY", raising=False)
    for f in ("qualify_from_env", "weekly_from_env", "check"):
        monkeypatch.setattr(wiring, f, lambda env=None: None)
    monkeypatch.setattr(altmount, "WebDavReader", lambda: None)
    monkeypatch.setattr(wiring, "substitute_deps", lambda cfg, **kw: substitute.Deps(*[None] * 8))
    monkeypatch.setattr(substitute, "make_restore", lambda d: lambda *a: d.page_open)
    run = runner.load_deps(runner.Config(db=str(tmp_path / "t.db"), gate_path_map=[("/a", "/b")])).substitute
    assert run(None, {}, True, plex_idle=lambda: True, head_min_s=120.0) is True
    assert run(None, {}, True, plex_idle=lambda: True) is False


def test_the_stored_picks_over_the_limit_go_smallest_first_and_each_is_read_once(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch, found=None)
    w.row = {**w.row, "nzb_path2": None}
    w.nzbs["big.nzb"], w.nzbs["huge.nzb"], w.nzbs["fit.nzb"] = b"b1,b2", b"h1,h2", b"f1,f2"
    w.stat.update({b"b1,b2": "ok", b"h1,h2": "ok", b"f1,f2": "missing"})
    w.st.kv_set(w.db, "backups:aaaaaaaaaaaaaaaa", {"list": [
        {"nzb": p, "hash": None, "seen": None, "proven": None, "diff": {"bytes": n}}
        for p, n in (("huge.nzb", 90 * GB), ("fit.nzb", 19 * GB), ("big.nzb", 60 * GB))]})
    res = w.sub.choose(w.db, w.row, w.deps)
    assert res["ok"] and res["path"] == "big.nzb"
    assert w.reads.count("fit.nzb") == 1 and w.reads.count("huge.nzb") == 1 and w.reads.count("big.nzb") == 2
    assert {"b1", "b2", "h1", "h2"} <= w.scored[0]  # the search knows every stored release


def test_the_pick_event_names_the_new_release(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch, bytes_=19 * GB)
    w.sub.substitute_release(w.db, w.row, w.deps)
    (ev,) = [e for e in w.st.events(w.db, "aaaaaaaaaaaaaaaa") if e["kind"] == "substitute_pick"]
    assert ev["detail"]["title"] == "Movie.2160p.Stored.Remux"


def test_the_pick_event_falls_back_to_the_nzbs_own_name(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, planned=b'<nzb><head><meta type="name">Movie.2160p.Own.Name</meta></head></nzb>')
    w.deps.ids_of = lambda raw: frozenset({"p1"}) if raw.startswith(b"<") else frozenset(raw.decode().split(","))
    w.sub.substitute_release(w.db, w.row, w.deps)
    (ev,) = [e for e in w.st.events(w.db, "aaaaaaaaaaaaaaaa") if e["kind"] == "substitute_pick"]
    assert ev["detail"]["title"] == "Movie.2160p.Own.Name"
