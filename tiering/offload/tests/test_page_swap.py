"""A play-screen open swaps a damaged file before play (runner._night_swaps with page=True)."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pytest  # noqa: E402

import test_backups as TB  # noqa: E402
import test_substitute_runner as TR  # noqa: E402
from test_substitute_swap import OLD  # noqa: E402
from tiering.offload import runner as R  # noqa: E402


def _page(tmp_path, monkeypatch, **kw):
    w, h, lost = TB._night(tmp_path, monkeypatch, **kw)
    seen = []
    real = h.deps.substitute

    def spy(db, row, apply, keep_name=True, plex_idle=None, head_min_s=None):
        seen.append(head_min_s)
        return real(db, row, apply, keep_name)
    h.deps.substitute = spy
    h.seen = seen
    return w, h, lost


def test_a_page_open_swaps_for_a_proven_backup_ahead_of_par2_with_a_small_head(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch, ruled_out=False)  # PAR2 could mend it: the night would wait
    assert h.run._night_swaps(w.db, lost, {}, page=True) == []
    h.run.join()
    assert TR.owner_id(w) != OLD and h.rd == [] and OLD not in h.run.night_swaps
    assert h.seen == [R.PAGE_HEAD_MIN_S]


def test_a_page_open_tries_the_unproven_backup_and_skips_a_dead_first_one(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch, proven=False)
    assert h.run._night_swaps(w.db, lost, {}, page=True) == []
    h.run.join()
    assert TR.owner_id(w) != OLD and h.rd == []


def test_a_page_open_with_no_backup_goes_to_the_redownload_flow(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch, proven=False, found=None)
    monkeypatch.setattr("offload.runner.backups.load", lambda *a: [])
    assert h.run._night_swaps(w.db, lost, {}, page=True) == lost
    assert h.calls == [] and TR.owner_id(w) == OLD


@pytest.mark.parametrize("what", ["page", "night", "trouble", "mass", "swapped", "swap failed"])
def test_only_a_page_open_on_a_loss_no_backup_takes_over_starts_the_rebuild(tmp_path, monkeypatch, what):
    w, h, lost = _page(tmp_path, monkeypatch)
    if not what.startswith("swap"):
        monkeypatch.setattr("offload.runner.backups.load", lambda *a: [])
    if what == "swap failed":
        monkeypatch.setattr(h.run, "_replace_one", lambda *a, **k: False)
        monkeypatch.setattr(h.run, "_replace_due", lambda *a: False)  # a try that ran: not a deferral
    if what == "mass":
        lost = [dict(lost[0], id=f"{i:016x}") for i in range(h.run.cfg.redownload_max + 1)]
    wants = []
    monkeypatch.setattr(h.run, "_want", lambda ev: wants.append(ev["id"]))
    h.run._on_lost(w.db, lost, {"provider_trouble": what == "trouble"}, page=what != "night")
    h.run.join()
    assert wants == ([OLD] if what in ("page", "swap failed") else [])
    assert bool([x for x in h.rd if x]) == (what != "swapped")  # the re-download flow gets the row as before


def test_the_rebuild_of_a_page_open_goes_on_with_no_viewer_and_ends_with_its_promote(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    monkeypatch.setattr("offload.runner.backups.load", lambda *a: [])
    seen, clock = [], h.run.clock

    def promote(db, row, apply, urgent=None, **k):
        monkeypatch.setattr(h.run, "clock", lambda: clock() + R.WATCHED_TTL + 1)  # nobody pressed play
        seen.append((row["id"], h.run._is_watched(row["id"]), urgent()))
        return R.ops.Result(False, row["id"], "offloaded", "stopped")
    h.deps.promote = promote
    h.run._on_lost(w.db, lost, {}, page=True)
    h.run.join()
    assert seen == [(OLD, False, True)] and h.run.page_fix == set()


def test_the_rebuild_of_a_page_open_gives_way_to_a_viewer_of_another_file(tmp_path, monkeypatch):
    _w, h, _lost = _page(tmp_path, monkeypatch)
    assert h.run._urgent(OLD) is False
    h.run.page_fix.add(OLD)
    assert h.run._urgent(OLD) is True
    h.run.promote_running.add("other")
    h.run.watched["other"] = h.run.clock()
    assert h.run._urgent(OLD) == R.ops.GIVE_WAY
    h.run.watched[OLD] = h.run.clock()  # its own viewer came
    assert h.run._urgent(OLD) is True


@pytest.mark.parametrize("want", ["starts", "refused", "no thread"])
def test_a_page_open_starts_the_rebuild_before_the_redownload_flow_and_only_a_few_at_once(tmp_path, monkeypatch, want):
    w, h, lost = _page(tmp_path, monkeypatch)
    monkeypatch.setattr("offload.runner.backups.load", lambda *a: [])
    lost, order = [dict(lost[0], id=f"{i:016x}") for i in range(R.PAGE_FIX_MAX + 1)], []
    h.run.cfg.redownload_max = len(lost)

    def _want(ev):
        order.append(ev["id"])
        if want == "no thread":
            raise RuntimeError("can't start new thread")
        if want == "starts":
            h.run.promote_running.add(ev["id"])
    monkeypatch.setattr(h.run, "_want", _want)
    h.run.redownloader = lambda: type("Rd", (), {"process": lambda *a, **k: order.append("process")})()
    h.run._hand_lost(w.db, lost, {}, page=True)
    ids = [r["id"] for r in lost]
    started = ids[:R.PAGE_FIX_MAX] if want == "starts" else ids
    assert order == started + ["process"]
    assert h.run.page_fix == (set(started) if want == "starts" else set())


def test_a_page_open_checks_a_restore_an_error_cut_off_but_not_one_that_runs(tmp_path, monkeypatch):
    w, h, _lost = _page(tmp_path, monkeypatch)
    row = dict(h.run.state.list_files(w.db, "offloaded")[0], rating_key="77", last_check_ts=-R.PAGE_CHECK_FRESH)
    monkeypatch.setattr(h.run.state, "list_files", lambda db, state: [row] if state == "promoting" else [])
    asked = []
    h.deps.weekly = lambda db, only=None, lost_hook=None: asked.append(only)
    h.run.promote_running.add(row["id"])
    assert not h.run._page_check(w.db, "77") and asked == []
    h.run.promote_running.clear()
    assert h.run._page_check(w.db, "77") and asked == [{row["id"]}]


def test_provider_trouble_means_no_page_swap(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    assert h.run._night_swaps(w.db, lost, {"provider_trouble": True}, page=True) == lost
    assert h.calls == []


def test_two_page_opens_in_a_row_start_one_swap(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    h.run.night_swaps.add(OLD)  # the first open's swap is running
    assert h.run._night_swaps(w.db, lost, {}, page=True) == []
    h.run.join()
    assert h.calls == []


def test_the_night_and_a_page_open_on_the_same_loss_start_one_swap(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    watching, swap, other, swaps = h.run._someone_watching, h.run._swap_lost, [], []

    def meanwhile(row, now, **k):  # the nightly check reaches the row while the page open still decides
        if not other:
            other.append(None)
            other.append(h.run._night_swaps(w.db, lost, {}))
        return watching(row, now, **k)
    monkeypatch.setattr(h.run, "_someone_watching", meanwhile)
    monkeypatch.setattr(h.run, "_swap_lost", lambda lr, *a: swaps.append(lr["id"]) or swap(lr, *a))
    assert h.run._night_swaps(w.db, lost, {}, page=True) == []
    h.run.join()
    assert other == [None, []] and swaps == [OLD] and h.rd == []  # the second check leaves the row to the first
    assert TR.owner_id(w) != OLD and OLD not in h.run.night_swaps


def test_a_row_that_is_not_swapped_is_not_kept_as_one_being_swapped(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    h.deps.open_holders = lambda p: [4242]  # a reader: the night hands the row on
    assert h.run._night_swaps(w.db, lost, {}) == lost and OLD not in h.run.night_swaps
    monkeypatch.setattr(h.run, "_someone_watching", lambda row, now, **k: 1 / 0)
    assert h.run._night_swaps(w.db, lost, {}, page=True) == lost  # the re-download flow takes it
    assert OLD not in h.run.night_swaps  # the next check takes the row up again


def test_a_viewer_parks_the_swap_and_it_runs_once_the_viewer_is_gone(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    h.fp.session = True  # somebody presses play
    assert h.run._night_swaps(w.db, lost, {}, page=True) == []
    h.run.join()
    assert h.calls == [] and TR.owner_id(w) == OLD and h.rd == []  # not handed to the re-download flow
    assert OLD in h.run.page_wait and OLD in h.run.night_swaps
    assert h.run._replace_due(w.db, OLD)  # no try was used: the 6 h cooldown does not hold it
    h.run.state.kv_set(w.db, f"substitute_defer:{OLD}", "x")  # the swap's own 1 h deferral
    h.run._page_swap_retry(w.db)  # too early
    assert h.calls == []
    h.fp.session = False
    w.t[0] += R.PAGE_SWAP_RETRY + 1
    h.run.clock = lambda: w.t[0]
    h.run._page_swap_retry(w.db)
    h.run.join()
    assert TR.owner_id(w) != OLD and OLD not in h.run.page_wait and OLD not in h.run.night_swaps


def test_a_file_somebody_has_open_is_never_swapped_by_a_page_open(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    h.deps.open_holders = lambda p: [4242]
    assert h.run._night_swaps(w.db, lost, {}, page=True) == []
    h.run.join()
    assert h.calls == [] and TR.owner_id(w) == OLD and OLD in h.run.page_wait


def test_a_wait_that_runs_out_hands_the_row_to_the_redownload_flow(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    h.deps.open_holders = lambda p: [4242]
    h.run._night_swaps(w.db, lost, {}, page=True)
    h.run.clock = lambda: w.t[0] + R.PAGE_SWAP_WAIT + 1
    h.run._page_swap_retry(w.db)
    assert h.rd == [lost] and OLD not in h.run.page_wait and OLD not in h.run.night_swaps


def test_a_page_open_hands_a_loss_on_before_the_backups_are_looked_at(tmp_path):
    from test_weekly import Env, ids_for
    e = Env(tmp_path, ["Alpha", "Bravo"])
    try:
        mid = ids_for("Bravo")[4]
        e.prim.ids.discard(mid)
        e.sec.ids.discard(mid)
        hooked = []
        e.run(only={f"{1:016x}"}, lost_hook=lambda lost, info: hooked.append(lost))
        assert [[x["id"] for x in h] for h in hooked] == [[f"{1:016x}"], []]  # at once, then the rest
    finally:
        e.close()


def test_a_stop_starts_no_parked_swap(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    h.fp.session = True
    h.run._night_swaps(w.db, lost, {}, page=True)
    h.run.join()
    h.fp.session = False
    h.run.clock = lambda: w.t[0] + R.PAGE_SWAP_RETRY + 1
    h.run.stop.set()
    h.run._page_swap_retry(w.db)
    h.run.join()
    assert h.calls == [] and TR.owner_id(w) == OLD and OLD in h.run.page_wait


def test_one_rows_trouble_goes_the_old_way_and_never_ends_the_check(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)

    def locked(db, id):
        raise RuntimeError("database is locked")
    monkeypatch.setattr("offload.runner.torrent.twin_of", locked)
    assert h.run._night_swaps(w.db, lost, {}) == lost  # no exception into the nightly check
    h.run.join()
    assert h.calls == [] and OLD not in h.run.night_swaps


def test_a_swap_thread_that_cannot_start_leaves_the_row_to_the_old_way(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)

    def no_thread(target):
        raise RuntimeError("can't start new thread")
    h.run._spawn = no_thread
    assert h.run._night_swaps(w.db, lost, {}, page=True) == lost
    assert OLD not in h.run.night_swaps and OLD not in h.run.page_wait


def test_a_parked_swap_whose_retry_could_not_start_is_tried_again(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    h.fp.session = True
    h.run._night_swaps(w.db, lost, {}, page=True)
    h.run.join()
    h.fp.session = False
    w.t[0] += R.PAGE_SWAP_RETRY + 1
    h.run.clock = lambda: w.t[0]
    real = h.run.state.kv_del

    def locked(db, key):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(h.run.state, "kv_del", locked)
    try:
        h.run._page_swap_retry(w.db)
    except RuntimeError:
        pass  # the page thread logs it and comes back
    monkeypatch.setattr(h.run.state, "kv_del", real)
    assert not h.run.page_wait[OLD]["busy"]
    h.run._page_swap_retry(w.db)
    h.run.join()
    assert TR.owner_id(w) != OLD and OLD not in h.run.page_wait and OLD not in h.run.night_swaps


def test_the_page_thread_outlives_a_database_that_is_busy_at_its_start(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    real, tries = h.run._open, []

    def opened():
        tries.append(1)
        if len(tries) == 1:
            raise RuntimeError("database is locked")
        h.run.stop.set()  # the second round got its connection: end the loop
        return real()
    h.run._open = opened
    h.run.page_wake.wait = lambda timeout=None: True  # no 60 s between the rounds
    h.run._page_check_forever()
    assert len(tries) == 2


def test_a_swap_thread_that_fails_still_hands_the_row_to_the_redownload_flow(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    h.run.night_swaps.add(OLD)
    h.run._replace_one = lambda id, why, head_min_s=None: False  # nothing swapped

    def locked(db, id):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(h.run.state, "get", locked)
    assert h.run._swap_lost(lost[0], {}, "why", False) is False
    assert h.rd == [lost] and OLD not in h.run.night_swaps


def test_a_parked_swap_is_kept_across_a_restart_and_runs_once_the_viewer_is_gone(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    h.fp.session = True
    assert h.run._night_swaps(w.db, lost, {}, page=True) == []
    h.run.join()
    kept = h.run.state.kv_list(w.db, R.PAGE_WAIT_KEY)
    assert list(kept) == [OLD] and kept[OLD]["lr"] == lost[0] and "busy" not in kept[OLD]
    # the restart: what the runner held in memory is gone, the kv record is read again
    h.run.page_wait.clear()
    h.run.night_swaps.clear()
    h.run._loaded = False
    h.run._load_persisted(w.db)
    assert OLD in h.run.page_wait and OLD in h.run.night_swaps  # no promote and no second swap meanwhile
    h.fp.session = False
    w.t[0] += R.PAGE_SWAP_RETRY + 1
    h.run.clock = lambda: w.t[0]
    h.run._page_swap_retry(w.db)
    h.run.join()
    assert TR.owner_id(w) != OLD and OLD not in h.run.page_wait and OLD not in h.run.night_swaps
    assert h.run.state.kv_list(w.db, R.PAGE_WAIT_KEY) == {}


def test_a_page_open_before_the_first_pass_keeps_the_swaps_the_last_run_parked(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    other = {"lr": {"id": "other"}, "info": {}, "why": "w", "until": 9e9, "next": 9e9, "pause": 120.0}
    h.run.state.kv_set(w.db, R.PAGE_WAIT_KEY + "other", other)
    h.fp.session = True
    assert not h.run._loaded  # the page thread runs before the first pass reads the kv
    h.run._night_swaps(w.db, lost, {}, page=True)
    h.run.join()
    mine = dict(h.run.page_wait[OLD])
    h.run._load_persisted(w.db)
    assert set(h.run.page_wait) == {OLD, "other"} == set(h.run.state.kv_list(w.db, R.PAGE_WAIT_KEY))
    assert h.run.page_wait[OLD] == mine and "other" in h.run.night_swaps


def test_the_kv_of_a_swap_that_runs_is_not_read_as_a_parked_one(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    h.run.state.kv_set(w.db, R.PAGE_WAIT_KEY + OLD, {"lr": lost[0], "info": {}, "why": "w", "until": 9e9, "next": 0, "pause": 120.0})
    h.run.night_swaps.add(OLD)  # this run's page open started the swap before the first pass
    h.run._load_persisted(w.db)
    assert OLD not in h.run.page_wait  # or a second swap of the row would start beside it
    h.run._swap_lost(lost[0], {}, "w", True)
    assert TR.owner_id(w) != OLD and h.run.state.kv_list(w.db, R.PAGE_WAIT_KEY) == {}


def test_a_database_fault_at_a_retry_does_not_park_the_swap_for_good(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    h.fp.session = True
    h.run._night_swaps(w.db, lost, {}, page=True)
    h.run.join()
    h.fp.session = False
    w.t[0] += R.PAGE_SWAP_RETRY + 1
    h.run.clock = lambda: w.t[0]
    real = h.run.state.kv_del

    def locked(*a):
        raise OSError("database is locked")
    monkeypatch.setattr(h.run.state, "kv_del", locked)
    with pytest.raises(OSError):  # the page thread logs it and comes back
        h.run._page_swap_retry(w.db)
    monkeypatch.setattr(h.run.state, "kv_del", real)
    h.run._page_swap_retry(w.db)
    h.run.join()
    assert TR.owner_id(w) != OLD and OLD not in h.run.page_wait


def test_the_pause_of_a_parked_swap_grows_to_a_cap_while_the_viewer_stays(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    h.deps.open_holders = lambda p: [4242]  # a download holds the file for hours
    h.run._night_swaps(w.db, lost, {}, page=True)
    h.run.join()
    h.run.clock = lambda: w.t[0]
    waits = []
    for _ in range(6):
        nxt = h.run.page_wait[OLD]["next"]
        waits.append(nxt - w.t[0])
        w.t[0] = nxt - 1
        h.run._page_swap_retry(w.db)  # not due yet: nothing changes
        assert h.run.page_wait[OLD]["next"] == nxt
        w.t[0] = nxt
        h.run._page_swap_retry(w.db)
    assert waits == [120.0, 240.0, 480.0, 480.0, 480.0, 480.0] and h.calls == []
    assert h.run.state.kv_get(w.db, R.PAGE_WAIT_KEY + OLD)["next"] == h.run.page_wait[OLD]["next"]


def _stat(status, missing=()):
    return lambda ids: {"primary": {"status": status, "missing_ids": list(missing)},
                        "secondary": {"status": status, "missing_ids": list(missing)}}


def test_a_piece_that_came_back_cancels_the_swap_at_the_second_look(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    lost[0].update(ids=["a@t", "b@t"], ts=w.t[0] - R.SWAP_LOOK_AGAIN_S - 1)  # decided earlier in the night
    asked = []
    h.deps.stat_ids = lambda ids: asked.append(list(ids)) or _stat("ok")(ids)
    assert h.run._night_swaps(w.db, lost, {}) == []
    h.run.join()
    assert asked == [["a@t", "b@t"]] and h.calls == [] and TR.owner_id(w) == OLD
    assert h.rd == [] and OLD not in h.run.night_swaps  # nothing is lost: no re-download either
    assert "articles_back" in [e["kind"] for e in h.run.state.events(w.db, OLD)]


@pytest.mark.parametrize("status, missing", [("missing", ["b@t"]), ("unchecked", [])])
def test_a_piece_still_gone_or_a_provider_that_cannot_be_asked_leaves_the_swap(tmp_path, monkeypatch, status, missing):
    w, h, lost = _page(tmp_path, monkeypatch)
    lost[0].update(ids=["a@t", "b@t"], ts=w.t[0] - R.SWAP_LOOK_AGAIN_S - 1)
    h.deps.stat_ids = _stat(status, missing)
    assert h.run._night_swaps(w.db, lost, {}) == []
    h.run.join()
    assert h.calls == [OLD] and TR.owner_id(w) != OLD


def test_a_decision_made_seconds_ago_is_not_looked_at_again(tmp_path, monkeypatch):
    w, h, lost = _page(tmp_path, monkeypatch)
    lost[0].update(ids=["a@t"], ts=w.t[0] - 5)
    asked = []
    h.deps.stat_ids = lambda ids: asked.append(ids) or _stat("ok")(ids)
    assert h.run._night_swaps(w.db, lost, {}, page=True) == []
    h.run.join()
    assert asked == [] and TR.owner_id(w) != OLD


def test_a_lost_row_carries_the_pieces_and_the_time_of_the_decision(tmp_path):
    from test_weekly import Env, ids_for
    e = Env(tmp_path, ["Alpha", "Bravo"])
    try:
        mid = ids_for("Bravo")[4]
        e.prim.ids.discard(mid)
        e.sec.ids.discard(mid)
        hooked = []
        e.run(only={f"{1:016x}"}, lost_hook=lambda lost, info: hooked.extend(lost), clock=lambda: 1234.0)
        assert [(x["id"], x["ids"], x["ts"]) for x in hooked] == [(f"{1:016x}", [mid], 1234.0)]
    finally:
        e.close()
