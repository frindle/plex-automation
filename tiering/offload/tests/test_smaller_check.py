"""The nightly check's share of the rows, the read-back of one chunk, and the backup top-up caps."""
import json
import os

import blake3
import pytest

from test_weekly import DAY15, Env
from tiering.offload import backups as wbk
from tiering.offload import newznab as nz
from tiering.offload import ops
from tiering.offload import weekly

DAY = 86400


def ok(_path):
    return {"total": 3, "missing": 0, "missing_ids": []}


def run(e, **kw):
    kw.setdefault("now", DAY15)
    kw.setdefault("stat_primary", ok)
    return weekly.run_weekly(None, stat_secondary=ok, indexers=e.indexers,
                             report_path=e.report, state=e.state, **kw)


def library(tmp_path, n, checked):
    e = Env(tmp_path, [f"F{i:03d}" for i in range(n)])
    for r in e.state.rows.values():
        r["last_check_ts"] = checked
    return e


@pytest.fixture
def thirty(monkeypatch):
    monkeypatch.setattr(weekly, "ROTATION_DAYS", 30)


def test_450_rows_are_checked_once_each_in_30_nights(tmp_path, thirty):
    e = library(tmp_path, 450, DAY15 - DAY)
    count = {k: 0 for k in e.state.rows}
    try:
        for night in range(30):
            now = DAY15 + night * DAY
            s = {}
            run(e, now=now, summary=s)
            hit = [k for k, r in e.state.rows.items() if r["last_check_ts"] == now]
            assert len(hit) == 15 and s["finished"] is True and s["unreached"] == []
            for k in hit:
                count[k] += 1
        assert set(count.values()) == {1}
    finally:
        e.close()


def test_a_finished_share_is_not_a_spent_budget(tmp_path, thirty):
    e = library(tmp_path, 450, DAY15 - DAY)
    try:
        s = {}
        run(e, summary=s)
        t = e.text()
        assert s["finished"] is True and "Time budget spent" not in t
        assert "Tonight's share: 15 of 450" in t
    finally:
        e.close()


def test_a_run_stopped_half_way_leaves_the_rest_of_the_share_first_next_night(tmp_path, thirty):
    e = library(tmp_path, 450, DAY15 - DAY)
    n = []
    try:
        s = {}
        run(e, summary=s, stop=lambda: n.append(1) or len(n) > 5)  # five rows, then stop
        assert s["finished"] is False and len(s["unreached"]) == 10
        left = list(s["unreached"])
        run(e, now=DAY15 + DAY, summary=(s2 := {}))
        assert s2["finished"] is True
        assert all(e.state.rows[k]["last_check_ts"] == DAY15 + DAY for k in left)
    finally:
        e.close()


def test_a_missed_night_catches_up_without_checking_everything(tmp_path, thirty):
    e = library(tmp_path, 450, DAY15 - 40 * DAY)  # the server was off for a month
    try:
        run(e)
        done = sum(1 for r in e.state.rows.values() if r["last_check_ts"] == DAY15)
        assert 15 < done <= 45
        late = list(e.state.rows.values())[:20]
        for r in e.state.rows.values():
            r["last_check_ts"] = DAY15 + DAY
        for r in late:
            r["last_check_ts"] = DAY15 - 31 * DAY
        run(e, now=DAY15 + 2 * DAY)
        assert all(r["last_check_ts"] == DAY15 + 2 * DAY for r in late)
        assert sum(1 for r in e.state.rows.values() if r["last_check_ts"] == DAY15 + 2 * DAY) == 20
    finally:
        e.close()


def test_a_night_the_provider_could_not_answer_does_not_use_up_the_share(tmp_path, thirty):
    from tiering.offload.nntp_stat import NntpUnavailable
    e = library(tmp_path, 450, DAY15 - DAY)

    def down(_path):
        raise NntpUnavailable("auth")
    try:
        run(e, stat_primary=down)
        assert not any(r["last_check_ts"] == DAY15 for r in e.state.rows.values())
        tonight = DAY15 + DAY
        run(e, now=tonight)
        assert sum(1 for r in e.state.rows.values() if r["last_check_ts"] == tonight) == 15
    finally:
        e.close()


def test_a_file_a_provider_never_answers_for_does_not_hold_the_front_for_good(tmp_path, thirty):
    from tiering.offload.nntp_stat import NntpUnavailable
    e = library(tmp_path, 450, DAY15 - 40 * DAY)
    bad = f"{0:016x}"

    def refuses(path):
        if path == e.state.rows[bad]["nzb_path"]:
            raise NntpUnavailable("protocol", "stat 501")
        return ok(path)
    trouble = []
    try:
        for k in range(weekly.UNANSWERED_NIGHTS + 2):
            s = {}
            run(e, stat_primary=refuses, now=DAY15 + k * DAY, summary=s)
            trouble.append(s["provider_trouble"])
        assert trouble == [True] * weekly.UNANSWERED_NIGHTS + [False, False]  # swaps are off on a night of trouble
        assert e.state.rows[bad]["last_check_ts"] == DAY15 + (weekly.UNANSWERED_NIGHTS - 1) * DAY
    finally:
        e.close()


def test_an_answer_starts_the_count_of_unanswered_nights_again(tmp_path, thirty):
    from tiering.offload.nntp_stat import NntpUnavailable
    e = library(tmp_path, 450, DAY15 - 40 * DAY)
    rid = f"{0:016x}"
    key = weekly.UNANSWERED_KEY + rid

    def refuses(path):
        if path == e.state.rows[rid]["nzb_path"]:
            raise NntpUnavailable("network")
        return ok(path)
    try:
        run(e, stat_primary=refuses)
        assert e.state.kv[key] == 1 and e.state.rows[rid]["last_check_ts"] == DAY15 - 40 * DAY
        run(e, now=DAY15 + DAY)
        assert key not in e.state.kv

        def down(_path):
            raise NntpUnavailable("network")
        run(e, stat_primary=down, now=DAY15 + 2 * DAY)
        assert not [k for k in e.state.kv if k.startswith(weekly.UNANSWERED_KEY)]  # an outage is no file's count
    finally:
        e.close()


def test_never_checked_rows_go_first(tmp_path, thirty):
    e = library(tmp_path, 450, DAY15 - 5 * DAY)
    first = sorted(e.state.rows)[-1]
    e.state.rows[first].pop("last_check_ts")
    try:
        run(e)
        assert e.state.rows[first]["last_check_ts"] == DAY15
    finally:
        e.close()


def test_only_is_not_limited(tmp_path, thirty):
    e = library(tmp_path, 450, DAY15 - DAY)
    try:
        ids = set(sorted(e.state.rows)[:100])
        run(e, only=ids)
        assert sum(1 for r in e.state.rows.values() if r["last_check_ts"] == DAY15) == 100
    finally:
        e.close()


# ---- the read-back

CS, HEAD, TAIL = 200, 100, 100


class Remote:
    def __init__(self, data, wrong_first=0, always_wrong=False):
        self.data, self.wrong, self.always, self.calls = data, wrong_first, always_wrong, 0

    def read_range(self, path, off, n):
        self.calls += 1
        b = self.data[off:off + n]
        if self.always or self.wrong > 0:
            self.wrong -= 1
            return bytes(len(b))
        return b


def with_chunks(tmp_path, e, rid):
    data = os.urandom(1000)
    mid = data[HEAD:-TAIL]
    blob = b"".join(blake3.blake3(mid[i:i + CS]).digest() for i in range(0, len(mid), CS))
    md = tmp_path / "man"
    md.mkdir(exist_ok=True)
    (md / f"{rid}.chunks").write_bytes(blob)
    (md / f"{rid}.json").write_text(json.dumps({"chunk_size": CS, "chunks_b3": blake3.blake3(blob).hexdigest()}))
    e.state.rows[rid].update(head_len=HEAD, tail_len=TAIL, size=1000)
    return data, str(md)


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(ops, "_sleep", lambda s: None)


def test_a_right_chunk_is_read_once_and_counted_in_bytes(tmp_path, no_sleep):
    e = Env(tmp_path, ["A"])
    rid = f"{0:016x}"
    data, md = with_chunks(tmp_path, e, rid)
    rd = Remote(data)
    try:
        assert run(e, reader=rd, manifest_dir=md) == []
        assert rd.calls == 1 and e.state.rows[rid]["last_ok_ts"] == DAY15
        assert "Read-back: 1 chunks, 200 B" in e.text()
    finally:
        e.close()


def test_a_wrong_chunk_that_reads_right_the_second_time_is_no_loss(tmp_path, no_sleep):
    e = Env(tmp_path, ["A"])
    rid = f"{0:016x}"
    data, md = with_chunks(tmp_path, e, rid)
    rd = Remote(data, wrong_first=1)
    try:
        assert run(e, reader=rd, manifest_dir=md) == []
        assert e.state.rows[rid]["state"] == "offloaded" and "readback_wrong" not in [k for _, k, _ in e.state.events]
        assert "wrong once then right" in e.text()
    finally:
        e.close()


def test_a_chunk_wrong_every_time_is_a_loss_like_a_gone_piece(tmp_path, no_sleep):
    e = Env(tmp_path, ["A"])
    rid = f"{0:016x}"
    data, md = with_chunks(tmp_path, e, rid)
    rd = Remote(data, always_wrong=True)
    lost, alerts = [], []
    try:
        promote = run(e, reader=rd, manifest_dir=md, lost_hook=lambda rows, info: lost.extend(rows), alert=alerts.append)
        assert [p["id"] for p in promote] == [rid] and [x["id"] for x in lost] == [rid]
        assert rd.calls > 2  # asked again, after pauses
        assert "readback_wrong" in [k for _, k, _ in e.state.events]
        assert any("reads wrong every time" in a for a in alerts)
    finally:
        e.close()


def test_wrong_bytes_on_many_files_in_one_night_are_provider_trouble_not_losses(tmp_path, no_sleep):
    e = Env(tmp_path, ["A", "B", "C"])
    md = None
    for rid in e.state.rows:
        _, md = with_chunks(tmp_path, e, rid)
    lost, alerts, s = [], [], {}
    try:
        promote = run(e, reader=Remote(os.urandom(1000), always_wrong=True), manifest_dir=md, summary=s,
                      lost_hook=lambda rows, info: lost.append((rows, info["provider_trouble"])), alert=alerts.append)
        assert promote == [] and lost == [([], True)] and s["provider_trouble"] is True
        assert not {"readback_wrong", "weekly_flag"} & {k for _, k, _ in e.state.events}
        assert len(alerts) == 1 and "3 files read back wrong bytes" in alerts[0]
        assert all(r["state"] == "offloaded" and "flagged" not in (r.get("restore_note") or "")
                   and r["last_check_ts"] == DAY15 for r in e.state.rows.values())  # not first again every night
    finally:
        e.close()


def test_two_files_that_read_wrong_are_still_losses(tmp_path, no_sleep):
    e = Env(tmp_path, ["A", "B"])
    md = None
    for rid in e.state.rows:
        _, md = with_chunks(tmp_path, e, rid)
    lost = []
    try:
        promote = run(e, reader=Remote(os.urandom(1000), always_wrong=True), manifest_dir=md,
                      lost_hook=lambda rows, info: lost.extend(rows))
        assert sorted(p["id"] for p in promote) == sorted(x["id"] for x in lost) == sorted(e.state.rows)
    finally:
        e.close()


def test_a_stop_ends_the_pauses_of_a_read_back_within_a_second(tmp_path, monkeypatch):
    e = Env(tmp_path, ["A", "B"])
    md = None
    for rid in e.state.rows:
        _, md = with_chunks(tmp_path, e, rid)
    slept, s = [], {}
    monkeypatch.setattr(ops, "_sleep", slept.append)
    rd = Remote(os.urandom(1000), always_wrong=True)
    try:
        # the stop comes 3 s into the first pause
        assert run(e, reader=rd, manifest_dir=md, summary=s, stop=lambda: len(slept) >= 3, rng=Dice(-1)) == []
        assert slept == [1.0, 1.0, 1.0] and rd.calls == 2  # no pause waited out: only the read at once
        assert s["finished"] is False and "readback_wrong" not in [k for _, k, _ in e.state.events]
        # not forgotten for a month: the row goes first the next night, at the chunk that read wrong
        rid = f"{0:016x}"
        at = HEAD + 3 * CS
        assert e.state.kv[weekly.RB_AGAIN_KEY + rid] == at and e.state.rows[rid].get("last_check_ts") is None
        e.state.rows[f"{1:016x}"]["state"] = "whole"
        rd.seen = []
        rd.read_range = lambda path, off, n: rd.seen.append(off) or bytes(n)
        monkeypatch.setattr(ops, "_sleep", lambda s: None)
        flagged = run(e, reader=rd, manifest_dir=md, now=DAY15 + DAY, rng=Dice(0))
        assert set(rd.seen) == {at} and [p["id"] for p in flagged] == [rid]
        assert weekly.RB_AGAIN_KEY + rid not in e.state.kv and e.state.rows[rid]["last_check_ts"] == DAY15 + DAY
    finally:
        e.close()


class Dice:
    def __init__(self, k):
        self.k = k

    def randrange(self, n):
        return self.k % n


def test_a_crash_after_a_wrong_read_back_does_not_forget_the_chunk(tmp_path, no_sleep):
    e = Env(tmp_path, ["A", "B"])
    rid, md = f"{0:016x}", None
    for r in e.state.rows:
        _, md = with_chunks(tmp_path, e, r)

    def boom(path):
        if path == e.state.rows[f"{1:016x}"]["nzb_path"]:
            raise SystemExit  # the runner dies at the second row, before the night's decision
        return ok(path)
    seen = []
    try:
        with pytest.raises(SystemExit):
            run(e, reader=Remote(os.urandom(1000), always_wrong=True), manifest_dir=md, stat_primary=boom,
                now=DAY15 + 40 * DAY, on_trouble=seen.append)
        assert e.state.rows[rid].get("last_check_ts") is None and weekly.RB_AGAIN_KEY + rid in e.state.kv
        assert seen == ["a chunk reads wrong"]  # the night's demotes wait from here on
    finally:
        e.close()


def test_an_undecided_chunk_that_reads_right_later_is_done(tmp_path, no_sleep):
    e = Env(tmp_path, ["A"])
    rid = f"{0:016x}"
    data, md = with_chunks(tmp_path, e, rid)
    e.state.kv[weekly.RB_AGAIN_KEY + rid] = HEAD + CS
    try:
        assert run(e, reader=Remote(data), manifest_dir=md) == []
        assert weekly.RB_AGAIN_KEY + rid not in e.state.kv and e.state.rows[rid]["last_check_ts"] == DAY15
    finally:
        e.close()


def test_a_file_with_more_gone_than_the_second_look_asks_for_gives_no_ids(tmp_path):
    e = Env(tmp_path, ["A"])
    gone = [f"g{i:03d}@t" for i in range(weekly.GONE_ASK_MAX + 1)]

    def none(_path):
        return {"total": 200, "missing": len(gone), "missing_ids": gone}
    none.check_ids = lambda ids: {"total": len(ids), "missing": len(ids), "missing_ids": list(ids)}
    lost = []
    try:
        weekly.run_weekly(None, stat_primary=none, stat_secondary=none, indexers=e.indexers, report_path=e.report,
                          state=e.state, now=DAY15, lost_hook=lambda rows, info: lost.extend(rows))
        # 100 of 101 coming back would call the swap off with a piece still gone
        assert [x["ids"] for x in lost] == [[]] and lost[0]["articles"] == weekly.GONE_ASK_MAX
    finally:
        e.close()


def test_one_wrong_read_and_then_no_answer_is_no_loss(tmp_path, no_sleep):
    e = Env(tmp_path, ["A"])
    _, md = with_chunks(tmp_path, e, f"{0:016x}")

    class WrongThenDown(Remote):
        def read_range(self, path, off, n):
            if self.calls:
                self.calls += 1
                raise OSError("down")
            return super().read_range(path, off, n)

    rd = WrongThenDown(os.urandom(1000), always_wrong=True)
    try:
        assert run(e, reader=rd, manifest_dir=md) == []
        assert rd.calls > 2 and "readback_wrong" not in [k for _, k, _ in e.state.events]
    finally:
        e.close()


def test_an_unknown_verdict_is_no_alarm_and_a_row_without_a_list_is_counted(tmp_path, no_sleep):
    e = Env(tmp_path, ["A", "B"])
    rid = f"{0:016x}"
    _data, md = with_chunks(tmp_path, e, rid)

    class Down:
        def read_range(self, *a):
            raise OSError("down")
    try:
        assert run(e, reader=Down(), manifest_dir=md) == []
        t = e.text()
        assert "1 unknown" in t and "1 files without a chunk list" in t
        assert "last_ok_ts" not in e.state.rows[rid]
    finally:
        e.close()


# ---- the top-up caps follow the configured budget

def test_the_caps_are_40_percent_of_the_day():
    assert wbk.fill_caps((10, 30)) == (3, 4, 12)
    assert wbk.fill_caps((100, 500)) == (50, 40, 200)
    assert wbk.fill_caps((6000, 7300)) == (730, 500, 2920)  # the owner's 500 a day


def test_the_day_is_the_sum_of_the_configured_indexers():
    c = nz.NewznabClient([nz.Indexer("a", "http://x", "k"), nz.Indexer("b", "http://y", "k")],
                         grab_budget=100, search_budget=500)
    assert wbk.day_budget(c) == (200, 1000)
    assert wbk.day_budget(object()) == wbk.DEFAULT_DAY
