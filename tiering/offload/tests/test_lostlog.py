"""The lost-pieces log is built from the events table: past losses are in it, test rows are not in the totals."""

import pytest

from fakes_intake import make_nzb
from tiering.offload import lostlog
from tiering.offload import newznab as nz
from tiering.offload import state as st

T0 = 1_700_000_000.0
DAY = 86400


@pytest.fixture
def db(tmp_path):
    d = st.open_db(str(tmp_path / "t.db"))
    yield d
    d.close()


def row(db, id, title, rel):
    st.upsert(db, {"id": id, "state": "offloaded", "title": title, "release_name": rel, "size": 10})


def ev(db, id, kind, ts, **detail):
    st.log_event(db, id, kind, detail)
    db.execute("UPDATE events SET ts=? WHERE seq=(SELECT MAX(seq) FROM events)", (ts,))
    db.commit()


def lines(db, tmp_path, **kw):
    path = str(tmp_path / lostlog.FILE)
    summary = lostlog.write(db, path, T0 + 40 * DAY, st, **kw)
    return open(path).read(), summary


def test_a_loss_that_ended_in_a_swap_a_recovered_file_and_nothing(db, tmp_path):
    for i, rel in enumerate(["A.2020.1080p-GRPX", "B.2020.1080p-GRPY", "C.2020.1080p-GRPX"]):
        row(db, f"{i:016x}", "ABC"[i], rel)
        ev(db, f"{i:016x}", "articles_gone", T0 + i, articles=3, found="nightly check", providers=["primary", "secondary"],
           posted=T0 - 800 * DAY, where=[0.25, 0.5])
    ev(db, f"{0:016x}", "release_dead", T0 + 10)
    ev(db, f"{1:016x}", "redownload_requested", T0 + 10)
    ev(db, f"{1:016x}", "lost_recovered", T0 + 20)
    text, summary = lines(db, tmp_path)
    assert "ended: swapped" in text and "ended: recovered" in text and "ended: not ended" in text
    assert "providers: primary, secondary" in text and "pieces: 3 at 25% to 50%" in text
    assert "upload age 800 days" in text and "found: nightly check" in text
    assert "- 1 to 3 years: 3" in text and "- GRPX: 2" in text and "- primary: 3" in text
    assert summary.startswith("Lost pieces: 3 logged") and "1 not ended" in summary
    assert "swapped to another release" in text and "re-download asked" in text


def test_an_old_database_with_old_events_shows_not_recorded(db, tmp_path):
    row(db, "a" * 16, "Old", "Old.2020-GRP")
    ev(db, "a" * 16, "articles_gone", T0, articles=2)  # an event from before the facts were written
    text, _ = lines(db, tmp_path)
    assert "upload age not recorded" in text and "providers: not recorded" in text
    assert "found: not recorded" in text and "at not recorded" in text and "- not recorded: 1" in text


def test_test_rows_are_listed_apart_and_not_counted(db, tmp_path):
    row(db, "a" * 16, "Real", "Real.2020-GRP")
    row(db, "b" * 16, "Probe", "Probe.2020-GRP")
    for id in ("a" * 16, "b" * 16):
        ev(db, id, "readback_wrong", T0, offset=5, where=[0.1, 0.2])
    text, summary = lines(db, tmp_path, is_test=lambda id: id.startswith("b"))
    assert "1 losses (test rows left out: 1)" in text and "## Test rows (not in the totals)" in text
    assert text.index("Probe") > text.index("## Test rows") and "Lost pieces: 1 logged" in summary


def test_nzb_facts_gives_the_post_date_and_where_the_ids_sit(tmp_path):
    p = nz.archive_nzb(make_nzb(["a@t", "b@t", "c@t", "d@t"]), str(tmp_path), "X.2020-GRP")
    posted, where = lostlog.nzb_facts(p, {"c@t"})
    assert where is not None and 0.4 < where[0] < 0.6
    assert lostlog.nzb_facts(str(tmp_path / "none.nzb"), {"c@t"}) == (None, None)


def test_two_losses_on_one_row_stay_apart_and_an_end_at_a_place_ends_only_that_one(db, tmp_path):
    rid = "a" * 16
    row(db, rid, "Two", "Two.2020-GRP")
    ev(db, rid, "articles_gone", T0, articles=2, where=[0.1, 0.2])
    ev(db, rid, "articles_gone", T0 + 1, articles=2, where=[0.15, 0.2])  # the same stretch found again: one loss
    ev(db, rid, "bad_chunk", T0 + 2, offset=8)  # of 10 bytes: another place
    ev(db, rid, "bad_chunk_recovered", T0 + 3, offset=8)
    es = lostlog.build(db, st)
    assert [(e["where"], e["outcome"]) for e in es] == [([0.1, 0.2], None), ([0.8, 0.8], "recovered")]
    ev(db, rid, "bad_chunk", T0 + 4, offset=8)
    ev(db, rid, "release_dead", T0 + 5)  # a swap ends every loss of the row
    assert [e["outcome"] for e in lostlog.build(db, st)] == ["swapped", "recovered", "swapped"]


def test_a_flag_before_the_loss_is_its_first_step_and_a_flag_alone_is_no_loss(db, tmp_path):
    rid = "a" * 16
    row(db, rid, "Flag", "Flag.2020-GRP")
    ev(db, rid, "weekly_flag", T0)
    assert lostlog.build(db, st) == []
    ev(db, rid, "articles_gone", T0 + 5, articles=1)
    assert lostlog.build(db, st)[0]["steps"] == ["flagged for promotion"]


@pytest.mark.parametrize("kind, outcome", [
    ("articles_back", "recovered"), ("parity_repaired", "recovered"), ("promoted", "recovered"), ("bulk_restore_done", "recovered"),
    ("restore_done", "swapped"), ("l_superseded", "retired"), ("l_gone", "retired")])
def test_every_event_that_ends_a_loss_ends_it(db, tmp_path, kind, outcome):
    rid = "a" * 16
    row(db, rid, "End", "End.2020-GRP")
    ev(db, rid, "articles_gone", T0, articles=1)
    ev(db, rid, kind, T0 + 1)
    assert [e["outcome"] for e in lostlog.build(db, st)] == [outcome]


def test_a_live_rebuild_is_a_row_event_and_a_step_of_the_loss(db, tmp_path):
    from types import SimpleNamespace

    from tiering.offload import runner as R
    rid = "a" * 16
    row(db, rid, "Live", "Live.2020-GRP")
    ev(db, rid, "bad_chunk", T0, offset=5)
    live = R.LiveStitch(SimpleNamespace(db=str(tmp_path / "t.db"), alerts=str(tmp_path / "alerts.jsonl"),
                                        alert_channel=None))
    live.id = rid
    live.started()
    live._alert("live_rebuild_held", reason="no GPU encoder opens")
    live._alert("live_rebuild_failed", reason="no release to rebuild from")
    assert [e["kind"] for e in st.events(db, rid)][1:] == [
        "live_rebuild_started", "live_rebuild_held", "live_rebuild_failed"]
    assert lostlog.build(db, st)[0]["steps"] == [
        "rebuild from another release started", "rebuild from another release held up",
        "rebuild from another release failed"]
