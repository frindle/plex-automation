"""A reader never gets an error while any release can be read: a read error from the remote is
retried while somebody waits (and handed to the rebuild once the copy says the file is not there),
and a rebuild that gives up keeps the chunks it fetched. Fakes only: no network, no GPU."""
import time

import blake3
import pytest

from tiering.offload import ops
from tiering.offload import state as st
from tiering.offload.tests.test_livestitch import FakeRescue, env  # noqa: F401
from tiering.offload.tests.test_ops import ID, MIB, Env, FakeReader, _punch_supported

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


def _quick(answer, alive=True):
    q = lambda: False  # noqa: E731
    q.erred, q.alive, q.srv = answer, lambda: alive, {}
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


# the second: a read that fails after the 206 went out (AltMount sends it before it reads the articles)
@pytest.mark.parametrize("err", ["webdav status 503", "read failed: IncompleteRead"])
def test_a_failing_server_is_waited_for_only_to_the_cap_while_the_replacement_answers(clock, err):
    r, q, asked = Flaky([OSError(err)] * 500), _quick(lambda absent: absent), []
    q.alive = lambda: asked.append(clock[0]) or True
    with pytest.raises(ops.ChunkMismatch) as e:
        ops._fetch_from(r, "/r/a.mkv", 0, len(DATA), DIGEST, 60.0, quick=q, patient=True)
    assert e.value.absent
    assert ops.FIVE_XX_CAP_S <= clock[0] < ops.FIVE_XX_CAP_S + 2 * ops.RETRY_MAX_DELAY
    assert asked[0] <= clock[0] - 60  # the pick (a minute or more) starts well before


def test_a_timeout_between_the_5xx_does_not_start_the_cap_over(clock):
    with pytest.raises(ops.ChunkMismatch):
        ops._fetch_from(Flaky([OSError("webdav status 500"), OSError("timed out")] * 250), "/r/a.mkv", 0, len(DATA), DIGEST,
                        60.0, quick=_quick(lambda absent: absent), patient=True)
    assert ops.FIVE_XX_CAP_S <= clock[0] < ops.FIVE_XX_CAP_S + 2 * ops.RETRY_MAX_DELAY


def test_the_chunks_after_a_capped_one_do_not_wait_the_cap_again_until_the_copy_reads_right(clock):
    q = _quick(lambda absent: absent)

    def fetch(errs):
        t = clock[0]
        try:
            ops._fetch_from(Flaky([OSError("webdav status 500")] * errs), "/r/a.mkv", 0, len(DATA), DIGEST, 60.0,
                            quick=q, patient=True)
        except ops.ChunkMismatch:
            pass
        return clock[0] - t
    assert fetch(500) >= ops.FIVE_XX_CAP_S
    assert fetch(500) == 0  # every chunk would stand still for 3 min: a viewer waits at each
    assert fetch(0) == 0 and fetch(500) >= ops.FIVE_XX_CAP_S  # it read right in between


def test_a_chunk_the_server_fails_on_comes_from_its_articles_before_any_rebuild(clock):
    r = Flaky([OSError("webdav status 500")] * 500)
    r.read_articles = lambda path, off, n: DATA
    assert ops._fetch_from(r, "/r/a.mkv", 0, len(DATA), DIGEST, 60.0, quick=_quick(lambda absent: absent),
                           patient=True) == DATA
    assert ops.FIVE_XX_CAP_S <= clock[0] < ops.FIVE_XX_CAP_S + 2 * ops.RETRY_MAX_DELAY


def test_5xx_while_the_replacement_cannot_be_read_either_is_an_outage_and_is_waited_out(clock):
    r = Flaky([OSError("webdav status 503")] * 60)  # our link or a whole provider is down
    assert ops._fetch_from(r, "/r/a.mkv", 0, len(DATA), DIGEST, 60.0,
                           quick=_quick(lambda absent: absent, alive=False), patient=True) == DATA
    assert clock[0] > 2 * ops.FIVE_XX_CAP_S


def test_5xx_past_the_cap_with_no_rebuild_to_take_it_still_waits(clock):
    r = Flaky([OSError("webdav status 503")] * 60)
    assert ops._fetch_from(r, "/r/a.mkv", 0, len(DATA), DIGEST, 60.0,
                           quick=_quick(lambda absent: None if absent else False), patient=True) == DATA


def test_no_answer_at_all_is_not_5xx_and_is_waited_out(clock):
    r = Flaky([OSError("timed out")] * 60)
    assert ops._fetch_from(r, "/r/a.mkv", 0, len(DATA), DIGEST, 60.0, quick=_quick(lambda absent: absent),
                           patient=True) == DATA


def test_the_whole_rest_is_gone_only_when_no_such_file_held_for_the_time_on_two_chunks():
    assert not ops._rest_gone({3: 0.0}, 10 * ops.ABSENT_GONE_S)  # one chunk, however long
    assert not ops._rest_gone({3: 0.0, 4: 1.0}, ops.ABSENT_GONE_S - 1)
    assert ops._rest_gone({3: 0.0, 4: 1.0}, ops.ABSENT_GONE_S)


class Rests(FakeRescue):
    """FakeRescue, noting each take's `rest`"""

    def __init__(self):
        super().__init__()
        self.rests = []

    def take(self, idx, rest=False, more=()):
        self.rests.append(bool(rest))
        return super().take(idx, rest, more)


class Takes(Rests):
    """writes none of the chunks it takes and gives up at the second: the test has seen what it came for by then"""

    def take(self, idx, rest=False, more=()):
        self.err = bool(self.rests)
        return super().take(idx, rest, more)

    def finished(self):
        return set()


class Holes(FakeReader):
    """`status` (until `up`, when given) for the chunks of the middle in `dead`; `gate(i)`, when given, is waited
    for before chunk i is answered"""

    def __init__(self, data, row, dead, gate=None, status=404, up=None):
        super().__init__(data)
        self.lo, self.hi, self.dead, self.gate = row["head_len"], row["size"] - row["tail_len"], dead, gate
        self.status, self.up = status, up

    def read_range(self, path, off, n):
        if self.lo <= off < self.hi:
            i, t = (off - self.lo) // (4 * MIB), time.monotonic() + 20
            while self.gate is not None and not self.gate(i) and time.monotonic() < t:
                time.sleep(0.005)
            if i in self.dead and (self.up is None or time.monotonic() < self.up):
                raise OSError(f"webdav status {self.status}")
        return super().read_range(path, off, n)


def test_a_chunk_the_last_copy_answers_5xx_for_while_the_others_come_right_goes_to_the_rebuild(env, short_budget, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ops, "FIVE_XX_CAP_S", 0.3)
    fake = Rests()
    fake.answers = lambda: True
    r = env.promote(Holes(env.data, st.get(env.db, ID), {1}, status=503, up=time.monotonic() + 4),
                    urgent=lambda: True, rescue=fake)
    assert r.ok and fake.rests == [False]  # taken long before the copy has it again, and alone


# the second: a chunk the fill has still reads right in an outage, from AltMount's cache of what was read last
@pytest.mark.parametrize("dead", [{0, 1}, {1}])
def test_5xx_while_the_replacement_does_not_answer_is_waited_out_however_long_the_cap(env, short_budget, monkeypatch, dead):  # noqa: F811
    monkeypatch.setattr(ops, "FIVE_XX_CAP_S", 0.3)
    fake = Rests()
    fake.answers = lambda: False
    r = env.promote(Holes(env.data, st.get(env.db, ID), dead, status=503, up=time.monotonic() + 2.5),
                    urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole" and fake.rests == []


def test_5xx_for_every_chunk_of_the_copy_sends_the_whole_rest_while_the_replacement_answers(env, short_budget, monkeypatch):  # noqa: F811
    # AltMount cannot open the file (its record of it is damaged): 500 for every range, for as long as anybody waits
    monkeypatch.setattr(ops, "FIVE_XX_CAP_S", 0.3)
    monkeypatch.setattr(ops, "ABSENT_GONE_S", 0.0)
    fake = Takes()
    fake.answers = lambda: True
    env.promote(Holes(env.data, st.get(env.db, ID), {0, 1}, status=500, up=time.monotonic() + 6),
                urgent=lambda: True, rescue=fake)
    assert fake.rests[:2] == [False, True]


def test_one_chunk_the_copy_does_not_have_goes_to_the_rebuild_alone_not_the_whole_rest_of_the_file(env, short_budget):  # noqa: F811
    fake = Rests()
    r = env.promote(Holes(env.data, st.get(env.db, ID), {1}), urgent=lambda: True, rescue=fake)
    assert r.ok and fake.rests == [False]


def test_no_such_file_on_chunk_after_chunk_sends_the_whole_rest_once_it_has_held(env, short_budget, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ops, "ABSENT_GONE_S", 0.0)  # the time is _rest_gone's own test
    fake = Takes()
    env.promote(Holes(env.data, st.get(env.db, ID), {0, 1}), urgent=lambda: True, rescue=fake)
    assert fake.rests[:2] == [False, True] and all(fake.rests[1:])  # the first chunk alone, the rest with the second


def test_a_chunk_read_right_between_two_absent_ones_starts_the_count_over(tmp_path, short_budget, monkeypatch):
    if not _punch_supported():
        pytest.skip("no PUNCH_HOLE")
    monkeypatch.setattr(ops, "ABSENT_GONE_S", 0.0)
    e = Env(tmp_path, size=60 * MIB)  # four chunks in the middle
    assert e.offload().ok
    row, fake = st.get(e.db, ID), Takes()

    def landed(k):  # the fill has written chunk k, so it has seen that read come right
        off = row["head_len"] + k * 4 * MIB
        with open(e.stub, "rb") as f:
            f.seek(off)
            return f.read(64) == e.data[off:off + 64]
    # chunk 0 is taken first, then 1 and 2 come right, and only then is chunk 3 answered
    gate = lambda i: i == 0 or bool(fake.rests) and (i < 3 or landed(1))  # noqa: E731
    e.promote(Holes(e.data, row, {0, 3}, gate), urgent=lambda: True, rescue=fake)
    e.db.close()
    assert fake.rests == [False, False]
