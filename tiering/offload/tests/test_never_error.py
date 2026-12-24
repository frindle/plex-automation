"""A reader never gets an error while any release can be read: a read error from the remote is
retried while somebody waits (and handed to the rebuild once the copy says the file is not there),
and a rebuild that gives up keeps the chunks it fetched. Fakes only: no network, no GPU."""
import time

import blake3
import pytest

from tiering.offload import ops
from tiering.offload import state as st
from tiering.offload.tests.test_livestitch import FakeRescue, env  # noqa: F401
from tiering.offload.tests.test_ops import ID, MIB, FakeReader

DATA = b"x" * 4096
DIGEST = blake3.blake3(DATA).digest()


class Flaky:
    def __init__(self, errs):
        self.errs, self.calls = list(errs), 0

    def read_range(self, path, off, n):
        self.calls += 1
        if self.errs:
            raise self.errs.pop(0)
        return DATA


def _quick(answer):
    q = lambda: False  # noqa: E731
    q.erred = answer
    return q


@pytest.fixture
def clock(monkeypatch):
    t = [0.0]
    monkeypatch.setattr(ops, "_mono", lambda: t[0])
    monkeypatch.setattr(ops, "_sleep", lambda s: t.__setitem__(0, t[0] + s))
    return t


def test_a_reader_waiting_keeps_an_outage_of_minutes_retried_past_the_budget(clock):
    r = Flaky([OSError("webdav status 503")] * 40)  # about 17 minutes of backoff, the budget is 60 s
    assert ops._fetch_from(r, "/r/a.mkv", 0, len(DATA), DIGEST, 60.0, quick=_quick(lambda absent: False),
                           patient=True) == DATA
    assert r.calls == 41 and clock[0] > 60


def test_a_first_copy_keeps_its_budget_so_the_twin_is_tried(clock):
    r = Flaky([OSError("webdav status 503")] * 40)
    with pytest.raises(OSError):
        ops._fetch_from(r, "/r/a.mkv", 0, len(DATA), DIGEST, 20.0, quick=_quick(lambda absent: False))
    assert clock[0] < 60


def test_nobody_waiting_keeps_the_old_budget(clock):
    r = Flaky([OSError("webdav status 503")] * 40)
    with pytest.raises(OSError):
        ops._fetch_from(r, "/r/a.mkv", 0, len(DATA), DIGEST, 60.0, quick=_quick(lambda absent: None), patient=True)
    assert clock[0] < 120


def test_a_second_404_in_a_row_hands_the_chunk_to_the_rebuild(clock):
    r = Flaky([OSError("webdav status 404")] * 5)
    with pytest.raises(ops.ChunkMismatch) as e:
        ops._fetch_from(r, "/r/a.mkv", 0, len(DATA), DIGEST, 60.0, quick=_quick(lambda absent: absent),
                        patient=True)
    assert e.value.absent and r.calls == 2


def test_a_404_between_other_errors_is_not_a_gone_file(clock):
    r = Flaky([OSError("webdav status 404"), OSError("webdav status 503"), OSError("webdav status 404")])
    assert ops._fetch_from(r, "/r/a.mkv", 0, len(DATA), DIGEST, 60.0, quick=_quick(lambda absent: absent),
                           patient=True) == DATA
    assert r.calls == 4


class Down(FakeReader):
    """the remote answers with an error until `up`, then as FakeReader"""

    def __init__(self, data, up, error=ConnectionError("remote down")):
        super().__init__(data)
        self.up, self.error = up, error

    def read_range(self, path, off, n):
        if time.monotonic() < self.up:
            raise self.error
        return super().read_range(path, off, n)


@pytest.fixture
def short_budget(monkeypatch):
    monkeypatch.setenv("TIERING_PROMOTE_RETRY_S", "1.2")  # the first pause is 1 s: a shorter budget never retries
    monkeypatch.setattr(ops, "RETRY_MAX_DELAY", 0.01)
    monkeypatch.setattr(ops, "_sleep", lambda s: time.sleep(0.002))


def test_an_outage_longer_than_the_budget_does_not_fail_a_promote_somebody_waits_on(env, short_budget):  # noqa: F811
    fake = FakeRescue()
    r = env.promote(Down(env.data, time.monotonic() + 2.5), urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole" and fake.taken is None


def test_the_same_outage_with_nobody_watching_fails_the_promote_as_before(env, short_budget):  # noqa: F811
    r = env.promote(Down(env.data, time.monotonic() + 2.5), urgent=lambda: False, rescue=FakeRescue())
    assert not r.ok and "remote down" in r.reason


class Told(FakeRescue):
    """keeps the alerts the fill sends through the rebuild (held)"""

    def __init__(self):
        super().__init__()
        self.told = []

    def held(self, why):
        self.told.append(why)


class Refusing(Down):
    """Down that keeps the offsets of the reads it refused"""

    def read_range(self, path, off, n):
        try:
            return super().read_range(path, off, n)
        except ConnectionError:
            self.refused = getattr(self, "refused", set()) | {off}
            raise


def test_a_watched_outage_is_told_once_however_many_reads_wait_in_it(env, short_budget, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ops, "OUTAGE_ALERT_S", 0.5)
    fake, down = Told(), Refusing(env.data, time.monotonic() + 2.5)
    r = env.promote(down, urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole"
    assert len(down.refused) > 1  # more than one read sat through it, each retried many times
    assert len(fake.told) == 1 and "viewer" in fake.told[0]


def test_an_outage_shorter_than_the_alert_time_is_not_told(env, short_budget):  # noqa: F811
    fake = Told()  # OUTAGE_ALERT_S as shipped: 2.5 s is far under it
    assert env.promote(Down(env.data, time.monotonic() + 2.5), urgent=lambda: True, rescue=fake).ok
    assert fake.told == []


class Twice(FakeReader):
    """two outages, one after the other: each of the first two chunks asked fails for `s` seconds"""

    def __init__(self, data, s):
        super().__init__(data)
        self.s, self.up = s, {}

    def read_range(self, path, off, n):
        if off in self.up or len(self.up) < 2:
            if time.monotonic() < self.up.setdefault(off, time.monotonic() + self.s):
                raise ConnectionError("remote down")
        return super().read_range(path, off, n)


def test_a_later_outage_is_told_again(env, short_budget, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ops, "OUTAGE_ALERT_S", 0.5)
    monkeypatch.setenv("TIERING_PROMOTE_STREAM_FETCHES", "1")  # the second starts when the first is over
    fake = Told()
    r = env.promote(Twice(env.data, 2.0), urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole" and len(fake.told) == 2


class Hangs(FakeReader):
    """the first read hangs for `s` seconds and then fails, as one does at the client's own time limit"""

    def __init__(self, data, s):
        super().__init__(data)
        self.s, self.first = s, True

    def read_range(self, path, off, n):
        if self.first:
            self.first = False
            time.sleep(self.s)
            raise TimeoutError("timed out")
        return super().read_range(path, off, n)


def test_a_read_that_hung_past_the_alert_time_is_told_at_its_first_error(env, short_budget, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ops, "OUTAGE_ALERT_S", 0.5)
    fake = Told()
    r = env.promote(Hangs(env.data, 1.0), urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole" and len(fake.told) == 1


class Missing(FakeReader):
    """the copy answers 404 for the range holding `dead`"""

    def __init__(self, data, dead):
        super().__init__(data)
        self.dead = dead

    def read_range(self, path, off, n):
        if off <= self.dead < off + n:
            raise OSError("webdav status 404")
        return super().read_range(path, off, n)


def test_a_stretch_the_copy_does_not_have_is_taken_by_the_rebuild_not_failed_as_an_io_error(env, short_budget):  # noqa: F811
    dead = st.get(env.db, ID)["head_len"] + 10
    fake = FakeRescue()
    r = env.promote(Missing(env.data, dead), urgent=lambda: True, rescue=fake)
    assert fake.taken is not None and r.ok and r.state == "whole", r


def test_a_stretch_the_rebuild_takes_is_no_outage_however_slow_the_404s_come(env, short_budget, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ops, "OUTAGE_ALERT_S", 1.0)
    dead = st.get(env.db, ID)["head_len"] + 10

    class Slow(Missing):
        def read_range(self, path, off, n):
            if off <= self.dead < off + n:
                time.sleep(0.6)
            return super().read_range(path, off, n)

    fake = Told()
    r = env.promote(Slow(env.data, dead), urgent=lambda: True, rescue=fake)
    assert fake.taken is not None and r.ok and fake.told == []


def test_a_404_with_nobody_watching_ends_as_before(env, short_budget):  # noqa: F811
    dead = st.get(env.db, ID)["head_len"] + 10
    fake = FakeRescue()
    r = env.promote(Missing(env.data, dead), urgent=lambda: False, rescue=fake)
    assert not r.ok and fake.taken is None


def test_a_play_from_the_start_has_the_fill_at_the_first_chunk_of_the_middle_while_the_head_plays(env):  # noqa: F811
    # tierfs asks for the middle at the first read (want = the end of the head); the fill starts at chunk 0 and
    # goes on in order, so a lost chunk is found and its stretch taken long before the viewer, who has the
    # head (20 minutes, or 20% of a short file) to play first, comes to it
    row = st.get(env.db, ID)
    reader = FakeReader(env.data, corrupt_at=row["head_len"] + 3 * 4 * MIB + 10)
    r = env.promote(reader, urgent=lambda: True, rescue=FakeRescue(), want=lambda: row["head_len"])
    assert r.ok
    offs = [o for o, _ in reader.calls if o >= row["head_len"]]
    assert offs[0] == row["head_len"] and offs[:4] == sorted(offs[:4])


def test_a_copy_that_keeps_answering_short_is_handed_to_the_rebuild_not_waited_on_for_ever(clock):
    # a range past the copy's end (416) reads as no bytes: no outage ends that
    r = Flaky([ops.ShortRead(0, len(DATA), 0)] * 500)
    with pytest.raises(ops.ChunkMismatch) as e:
        ops._fetch_from(r, "/r/a.mkv", 0, len(DATA), DIGEST, 60.0, quick=_quick(lambda absent: absent),
                        patient=True)
    assert e.value.absent and r.calls == 2


def test_a_held_stretch_alert_is_wired_to_the_runner_alerts(monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace

    from tiering.offload import runner as R
    alerts = tmp_path / "alerts.jsonl"
    live = R.LiveStitch(SimpleNamespace(db="unused", alerts=str(alerts), alert_channel=None))
    live.id = "abcdef0123456789"
    resc = live.make({"id": live.id, "head_len": 0, "size": 10, "tail_len": 0}, str(tmp_path / "s.mkv"),
                     str(tmp_path / "s.fill"), 4, 1, None)
    resc._on_hold("_NoGpu: no GPU encoder opens")
    rec = json.loads(alerts.read_text().splitlines()[-1])
    assert rec["kind"] == "live_rebuild_held" and "GPU" in rec["reason"]
