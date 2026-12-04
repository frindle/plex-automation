"""Gaps the other scenarios leave: tierfs restarts and crashes under a reader, throughput past
the head, a provider outage and a takedown, season packs, multi-episode files and specials,
and the subtitle files that sit next to an offloaded video.

A test marked with `defect(...)` proves a known product bug or a harness limit: it fails today and
is expected to (strict xfail). When it is fixed the test passes and pytest reports it, so the
mark must come off.
"""
import hashlib
import os
import threading
import time
import urllib.request

import pytest

import stack as S

MOVIE = "Movies/Alpha Movie (2001)/Alpha.Movie.2001.1080p.WEB-GRP.mkv"
MOVIE2 = "Movies/Beta Movie (2002)/Beta.Movie.2002.1080p.WEB-GRP.mkv"


class Defect(AssertionError):
    """Raised only at the assert that shows a known defect. A defect test is
    xfail(raises=Defect), so a setup that times out for another reason is a failure, not an XFAIL."""


def defect(reason):
    return pytest.mark.xfail(strict=True, raises=Defect, reason=reason)


def must(cond, msg=""):
    """The assert of a defect test: a false condition is the known defect."""
    if not cond:
        raise Defect(msg)


def offloaded(stack, *fs, timeout=120):
    stack.start()
    stack.wait_state(list(fs), "offloaded", timeout=timeout)


def kinds(stack, f=None):
    return [e["kind"] for e in stack.db_events(f)]


def remote_range_sha(stack, f, start, end):
    with open(os.path.join(stack.remote, f["remote"]), "rb") as fh:
        fh.seek(start)
        return hashlib.sha256(fh.read(end - start)).hexdigest()


def run_in_thread(fn):
    box = {}

    def run():
        try:
            box["ok"] = fn()
        except BaseException as e:  # noqa: BLE001 - the test reads what the reader saw
            box["err"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, box


# ------------------------------------------------------------------ (a) tierfs restart or crash

needs_real_mount = pytest.mark.skipif(not S.TIERFS_BIN, reason="needs the real tierfs mount")
needs_tierfs = pytest.mark.skipif(
    not S.TIERFS_BIN or S.TIERFS_BIN.endswith(".sh"),
    reason="needs the tierfs binary run by the stack (the container run is covered by "
           "test_tiering_compose.sh)")


def sequential_read(path, start=0, pause=0.0):
    """Read from `start` to the end in 1 MiB blocks (as a player does); returns the sha256 of
    what arrived. Raises OSError when tierfs goes away under the reader."""
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as fh:
        fh.seek(start)
        while True:
            b = fh.read(S.MIB)
            if not b:
                break
            h.update(b)
            if pause:
                time.sleep(pause)
    return h.hexdigest()


@needs_tierfs
@pytest.mark.parametrize("kind", ["play", "download", "scan"])
def test_tierfs_killed_under_a_reader_then_back(stack, kind):
    """tierfs is killed while a player is in the middle of the file, a sync download
    reads it, or a library scan does. The reader must get an error (or the right bytes), never
    wrong ones. After tierfs comes back the same read works, no row is stuck, and the arr
    record and the Plex item are untouched."""
    f = stack.add("m", MOVIE, size=96 * S.MIB)
    offloaded(stack, f)
    row = stack.row(f)
    stack.remote_ctl(rate_bps=6 * S.MIB)  # a read of the middle now takes seconds: time to kill
    start = row["head_len"] if kind == "play" else 0
    if kind == "scan":
        t, box = run_in_thread(lambda: stack.read_through(f))
    else:
        t, box = run_in_thread(lambda: sequential_read(f["disk"], start))
    time.sleep(2.5)
    stack.stop_tierfs()
    t.join(60)
    assert not t.is_alive(), "the reader hung after tierfs died"
    if "ok" in box:  # it may have finished from what was already local
        want = f["sha256"] if kind != "play" else remote_range_sha(stack, f, start, f["size"])
        assert box["ok"] == want, "the reader got wrong bytes while tierfs died"
    else:
        assert isinstance(box["err"], OSError), box
    stack.restart_tierfs()
    stack.remote_ctl()
    S.wait_until(lambda: stack.state_of(f) in ("offloaded", "whole"), 120,
                 what=lambda: f"the row to settle\n{stack.row(f)}\n" + stack.log_tail())
    if kind == "scan":
        assert stack.state_of(f) == "offloaded"
    assert stack.read_through(f) == f["sha256"], stack.why_changed(f)
    assert stack.player_read(f, timeout=60) == f["sha256"]
    stack.wait_state(f, "whole", timeout=90)
    assert S.sha256_file(f["disk"]) == f["sha256"]
    assert stack.leftovers() == []
    assert stack.radarr.movies[0]["movieFile"]["path"] == f["arr"]
    assert stack.plex.items[0]["files"] == [f["share"]]
    assert "failed" not in {r["state"] for r in stack.rows()}


@needs_tierfs
def test_tierfs_restart_leaves_no_dangling_link_for_the_runner(stack):
    """With tierfs down the runner must keep its hands off: no row is failed or lost, and
    when tierfs is back the file reads as before."""
    f = stack.add("m", MOVIE)
    offloaded(stack, f)
    stack.stop_tierfs()
    time.sleep(6)  # several runner passes with a dead mount
    assert stack.state_of(f) == "offloaded", stack.log_tail()
    assert not [e for e in kinds(stack, f) if "lost" in e or "fail" in e]
    stack.restart_tierfs()
    assert stack.read_through(f) == f["sha256"]
    assert os.path.islink(f["disk"])


# ------------------------------------------------------------------ (b) throughput past the head

PROVIDER_BPS = 40 * S.MIB  # about 320 Mb/s, a decent Usenet provider
REMUX_BPS = int(12.5e6)  # a 4K remux at 100 Mb/s


def paced_play(path, start, end, rate, out):
    """Play [start, end) of `path` at `rate` bytes a second, as a player buffering a little
    ahead does, and note how late the data arrives. `out` gets: sha256, first (seconds the
    first read took), worst (slowest later read), lag (how far behind the clock the stream ended)."""
    h = hashlib.sha256()
    t0 = time.monotonic()
    pos, worst, first = start, 0.0, None
    with open(path, "rb", buffering=0) as fh:
        fh.seek(start)
        while pos < end:
            n = min(S.MIB, end - pos)
            r0 = time.monotonic()
            b = fh.read(n)
            took = time.monotonic() - r0
            if not b:
                raise OSError("short read")
            if first is None:
                first = took
            else:
                worst = max(worst, took)
            h.update(b)
            pos += len(b)
            due = t0 + (pos - start) / rate
            now = time.monotonic()
            if now < due:
                time.sleep(due - now)
    out.update(sha256=h.hexdigest(), first=first, worst=worst,
               lag=max(0.0, time.monotonic() - (t0 + (end - start) / rate)))


def play_from_minute(stack, f, minute, total_minutes, out):
    """Play from `minute` to where the local tail starts. The tail is local, so the clock of a play
    that runs into it would give the fill 2.7 s of slack to catch up: the lag is measured where the
    fill's work ends."""
    start = f["size"] * minute // total_minutes
    end = f["size"] - stack.row(f)["tail_len"]
    paced_play(f["disk"], start, end, REMUX_BPS, out)
    out["want"] = remote_range_sha(stack, f, start, end)


def fill_problems(o):
    """What is wrong with how a stream was served (empty: it was served on time)."""
    out = []
    if o["sha256"] != o["want"]:
        out.append("the stream got wrong bytes")
    if o["first"] >= 3:
        out.append(f"the first read past the head took {o['first']:.1f}s")
    if o["worst"] >= 1.5:
        out.append(f"a read stalled for {o['worst']:.1f}s")
    if o["lag"] >= 1.5:
        out.append(f"the fill fell {o['lag']:.1f}s behind the player")
    return out


def play_streams(stack, streams, rate_bps):
    """`streams` offloaded files, each played at 100 Mb/s from minute 15, while the remote as a
    whole is limited to `rate_bps`. Returns each stream's measurements."""
    fs = [stack.add(f"m{i}", rel, size=200 * S.MIB, minutes=120)
          for i, rel in enumerate((MOVIE, MOVIE2)[:streams])]
    offloaded(stack, *fs)
    for f in fs:
        assert stack.row(f)["head_len"] >= f["size"] // 6, "the head is under 20 minutes"
    stack.remote_ctl(rate_bps=rate_bps)
    outs = [{} for _ in fs]
    ts = [run_in_thread(lambda f=f, o=o: play_from_minute(stack, f, 15, 120, o))
          for f, o in zip(fs, outs)]
    for t, box in ts:
        t.join(240)
        assert not t.is_alive(), "a stream never finished\n" + stack.log_tail()
        assert "err" not in box, box
    stack.remote_ctl()
    return outs


@needs_real_mount
@pytest.mark.parametrize("streams", [1, 2])
def test_fill_stays_ahead_of_a_4k_remux_past_the_head(stack, streams):
    """Critic 14. The remote is throttled to a provider's speed (about 320 Mb/s). One stream (or
    two at once) plays an offloaded file at 100 Mb/s from minute 15, across the end of the 20
    minute head, up to the local tail. Every byte must arrive on time: no stall past 1.5 s, and
    the stream ends within 1.5 s of the clock."""
    for o in play_streams(stack, streams, PROVIDER_BPS):
        assert not fill_problems(o), (fill_problems(o), o)


@needs_real_mount
@pytest.mark.parametrize("streams", [1, 2])
def test_throughput_check_fails_a_remote_that_is_too_slow(stack, streams):
    """The negative control of the test above: with the remote at 0.8 of what the streams
    need, the same checks must find the fill late."""
    slow = int(0.8 * REMUX_BPS * streams)
    outs = play_streams(stack, streams, slow)
    assert any(fill_problems(o) for o in outs), outs


def test_the_throttle_really_limits_the_remote(stack):
    """The harness check behind the throughput test: 8 MiB at 4 MiB/s takes about two seconds."""
    f = stack.add("m", MOVIE, size=16 * S.MIB, alt=False)
    stack.remote_ctl(rate_bps=4 * S.MIB)
    req = urllib.request.Request(
        f"http://127.0.0.1:{stack.dav_port}/{f['remote']}",
        headers={"Range": f"bytes=0-{8 * S.MIB - 1}", "Authorization": "Basic ZGF2OmRhdnBhc3M="})
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=30) as r:
        assert len(r.read()) == 8 * S.MIB
    took = time.monotonic() - t0
    assert 1.5 < took < 6, took


# ------------------------------------------------------------------ (c) outage and takedown

@pytest.mark.parametrize("down", [503, "reset"])
def test_a_short_remote_outage_is_a_clean_error_and_then_recovers(stack, down):
    """The whole WebDAV remote goes down for a moment (a 503, or connections cut). The player gets
    an error, not a hang, and nothing changes: the row stays offloaded and L stays the link. When
    the remote is back the file plays and comes back whole. (A long outage: see below.)"""
    f = stack.add("m", MOVIE)
    offloaded(stack, f)
    stack.remote_ctl(down=down)
    t0 = time.monotonic()
    with pytest.raises(OSError) as err:
        stack.player_read(f, timeout=25)
    took = time.monotonic() - t0
    if stack.real:
        assert took < 15, f"the error took {took:.0f}s: that is a hang, not a clean error"
    else:  # the emulated mount: the reader's own 25 s wait would end it whatever the product does
        assert "fill failed" in str(err.value), \
            f"no failed fill line after {took:.0f}s: {err.value}"
    time.sleep(1)
    assert stack.state_of(f) in ("offloaded", "promoting"), stack.row(f)
    assert os.path.islink(f["disk"])
    assert not [e for e in kinds(stack, f) if "lost" in e]
    stack.remote_ctl()
    comes_back_once_the_remote_does(stack, f)


def comes_back_once_the_remote_does(stack, f):
    """No restart: the player reads the file from the remote at once (tierfs does not wait out a
    promote that is not running), and keeps playing. The file comes back whole once a want lands
    after WANT_SPACING (60 s) since the last failed wanted try, so the player keeps reading: every
    read sends a want. A row left in back-off (RETRY_DELAY 300 s), failed or stuck fails here."""
    got = {}

    def reads_right():
        try:
            got["sha"] = stack.player_read(f, timeout=25)
        except OSError:
            time.sleep(1)
            return False
        return True

    S.wait_until(reads_right, 100, poll=0, what=lambda: "the player to read the file once the "
                 "remote is back, with no restart\n" + stack.log_tail(25))
    assert got["sha"] == f["sha256"]
    # The player keeps playing: each read sends a want, and one that lands after WANT_SPACING
    # starts the promote (a want inside it is dropped).
    end = time.monotonic() + 60 + 60
    while stack.state_of(f) != "whole" and time.monotonic() < end:
        try:
            assert stack.player_read(f, timeout=25) == f["sha256"]
        except OSError:
            pass
        time.sleep(2)
    stack.wait_state(f, "whole", timeout=60)
    assert S.sha256_file(f["disk"]) == f["sha256"]
    assert stack.leftovers() == []


@needs_real_mount  # the emulated mount raises no player waits: a flagged promote there only retries
@pytest.mark.parametrize("down", [503, "reset"])
def test_a_long_remote_outage_does_not_lose_the_file(stack, down):
    """The WebDAV remote stays down while a player keeps retrying, until READ_ERROR_LIMIT (3)
    promotes in a row have ended on a read error. The outage is the remote's, not Usenet's: every
    article is still on both providers. Those strikes span minutes, far less than
    READ_ERROR_SPAN_S, so the row is not failed 'promote_unreadable_remote' and the lost path
    (lost_exact_file) never deletes the arr's file. When the remote is back the file plays and
    comes back whole."""
    f = stack.add("m", MOVIE)
    offloaded(stack, f)
    stack.remote_ctl(down=down)

    def errors():
        return kinds(stack, f).count("promote_read_error")

    def player_keeps_trying():
        try:
            stack.player_read(f, timeout=25)
        except OSError:
            pass
        time.sleep(0.5)
        return errors() >= 3 or "promote_unreadable_remote" in kinds(stack, f)

    def promote_times():
        evs = [e for e in stack.db_events(f) if e["kind"].startswith("promote")]
        t0 = next((e["ts"] for e in evs if e["kind"] == "promote_read_error"), None)
        return [(e["kind"], round(e["ts"] - t0, 1)) for e in evs] if t0 is not None else []

    # Three strikes are wants READ_ERROR_LIMIT x WANT_SPACING apart, and a fallback read to the
    # dead remote sends no wants while it fails (about 20 s), so each strike can come late.
    S.wait_until(player_keeps_trying, 240, poll=0, what=lambda: "the third promote read error; "
                 f"promote events (s since the first error) {promote_times()}\n" + stack.log_tail(25))
    time.sleep(8)  # the lost path would act once the row is failed
    ks = kinds(stack, f)
    assert ks.count("promote_read_error") >= 3, ks
    assert not [e for e in ks if "lost" in e or "unreadable" in e], ks
    assert stack.state_of(f) in ("offloaded", "promoting"), stack.row(f)
    assert stack.radarr.deleted == [] and stack.radarr.commands == [], stack.radarr.commands
    stack.remote_ctl()
    comes_back_once_the_remote_does(stack, f)


@needs_real_mount  # a flagged promote needs the player waits of the real mount
def test_one_usenet_provider_down_is_not_a_lost_verdict(stack):
    """One NNTP provider answers 502 during the weekly check and the other is missing one article:
    the check cannot say the file is gone. It flags the file for a promote (a safe, reversible
    step) and never reaches a lost verdict: nothing is deleted in the arr and the file comes back
    whole."""
    f = stack.add("m", MOVIE)
    offloaded(stack, f)
    stack.stop()
    stack.nntp1.greeting_code = "502"
    stack.nntp2.ids.discard(f["ids"][3])
    stack.age_weekly()
    stack.start()
    S.wait_until(lambda: stack.state_of(f) == "whole", 120,
                 what=lambda: f"the promote; events {kinds(stack, f)}\n" + stack.log_tail(25))
    ks = kinds(stack, f)
    assert "weekly_flag" in ks, ks
    assert not [e for e in ks if "lost" in e], ks
    assert stack.radarr.deleted == [] and stack.radarr.commands == []
    assert S.sha256_file(f["disk"]) == f["sha256"]
    assert stack.leftovers() == []


def takedown_until_new_file(stack, f, **env):
    """The upload is taken down (articles gone on every provider, the remote cannot serve it);
    the weekly check finds it and the arr is asked for a new copy; the arr then imports one over
    the dead link and the runner registers it. Returns the old row."""
    # the lost verdict must hold twice, TIERING_LOST_CONFIRM_DELAY_S apart (an hour by default):
    # the harness cannot wait an hour, so the second look is due at once
    env.setdefault("TIERING_LOST_CONFIRM_DELAY_S", "0")
    # Radarr lists a movie with its imdb id and the stand-in lists none; the lost flow deletes
    # nothing for an arr item whose id it cannot compare with the row's
    stack.radarr.movies[0]["imdbId"] = "tt1000001"
    offloaded(stack, f)
    stack.stop()
    row = stack.row(f)
    for n in (stack.nntp1, stack.nntp2):
        n.ids -= set(f["ids"])
    gone = os.path.join(stack.remote, f["remote"])
    os.rename(gone, gone + ".gone")
    stack.age_weekly()
    # The weekly check flags the row at the first provider that misses an article. If a runner pass
    # reads that flag before the check has asked the second provider, the pass promotes the row
    # ('promoting'); the second flag's write then fails and the lost verdict is skipped (weekly.py,
    # flag/write). The pass reads Plex right after it starts the check, so holding Plex lets the
    # check (milliseconds on the stand-in NNTP) finish both providers before the pass sees a flag.
    stack.plex.delay = 2.0
    stack.start(**env)
    S.wait_until(lambda: stack.radarr.commands, 120,
                 what=lambda: f"the arr to be asked for a new copy; events {kinds(stack, f)}\n"
                 + stack.log_tail(25))
    stack.plex.delay = 0.0
    assert stack.radarr.commands[0]["name"] == "MoviesSearch"
    assert str(stack.row(f)["restore_note"]).startswith("lost:"), stack.row(f)
    assert stack.row(f)["state"] == "failed"
    # nothing was destroyed before the new file exists
    assert os.path.exists(row["stub_path"]) and stack.manifest(f) is not None
    assert os.path.exists(row["nzb_path"])
    # the arr imports the new download over the dead link
    new = os.urandom(5 * S.MIB)
    tmp = f["disk"] + ".new"
    with open(tmp, "wb") as fh:
        fh.write(new)
    os.replace(tmp, f["disk"])
    stack.radarr.movies[0]["movieFile"] = {"id": 99, "path": f["arr"], "size": len(new),
                                           "sceneName": "New.Release.1080p.WEB-OTHER"}
    stack.stop()
    stack.start(**env)  # register runs at the start of a run
    S.wait_until(lambda: any(r["state"] == "whole" and r["lib_path"] == f["share"]
                             for r in stack.rows()), 60,
                 what=lambda: f"the new file to be a normal row; {stack.rows()}\n"
                 + stack.log_tail(25))
    with open(f["disk"], "rb") as fh:
        assert fh.read() == new, "the new file was changed"
    assert not os.path.islink(f["disk"])
    return row


@needs_real_mount  # the emulated mount raises no player waits: a flagged promote there only retries
def test_takedown_follows_the_lost_and_redownload_path(stack):
    """The upload was taken down. The weekly check finds that, the arr is asked for a new copy,
    and until one arrives nothing is deleted: L, the stub and the manifest stay. When the new file
    lands, it is a normal file and the old row lets go of the path."""
    f = stack.add("m", MOVIE)
    takedown_until_new_file(stack, f)


@needs_real_mount
@defect("two causes keep the old stub (20 min of head plus the tail), manifest and NZB after the "
        "new file lands: the row stays failed 'lost: re-downloaded', which is not in "
        "runner.ORPHAN_NOTES; and register sets lib_path=None on that row (register.py), so "
        "_orphan_one derives an empty extension and _orphan_stub refuses '<id><ext>'. Adding the "
        "note alone keeps the stub. OFFLOAD_DESIGN.md lists 'the stub and manifest of a lost row "
        "stay' as a known limit; tierfs keeps listing the id")
def test_takedown_cleans_the_old_stub_after_the_new_file(stack):
    f = stack.add("m", MOVIE)
    row = takedown_until_new_file(stack, f, TIERING_ORPHAN_GRACE_DAYS="0.00005")
    try:
        S.wait_until(lambda: not os.path.exists(row["stub_path"]), 60,
                     what=lambda: "the old stub to go after the orphan grace\n" + stack.log_tail(25))
    except AssertionError as e:
        raise Defect(str(e)) from None
    must(stack.manifest(f) is None, "the manifest stays")
    must(stack.leftovers() == [], stack.leftovers())


# ------------------------------------------------------------------ (d) packs, multi-episode, specials

def nzb_ids(path):
    """The message-ids and the file subjects of an archived NZB."""
    import gzip
    import xml.etree.ElementTree as ET
    with open(path, "rb") as fh:
        raw = fh.read()
    root = ET.fromstring(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
    ids = [e.text for e in root.iter() if e.tag.endswith("segment")]
    subjects = [e.get("subject") for e in root.iter() if e.tag.endswith("file")]
    return ids, subjects


def test_season_pack_offloads_and_comes_back_in_order(stack):
    """The indexer lists the season as ONE pack NZB and no release of a single episode. Each
    episode is cut out of that NZB, qualifies, is offloaded and reads back with its own bytes;
    a play of the third brings the whole season back, in order."""
    eps = stack.add_pack(1, n=4)
    offloaded(stack, *eps)
    assert [r["state"] for r in stack.rows()].count("offloaded") == 4
    for f in eps:
        row = stack.row(f)
        ids, subjects = nzb_ids(row["nzb_path"])
        assert ids == f["ids"], "the row's NZB is not the episode cut out of the pack"
        assert len(subjects) == 1 and f["release"] in subjects[0]
        # the restore path is the episode of the second pack, a different upload
        ids2, subjects2 = nzb_ids(row["nzb_path2"])
        assert ids2 == f["alt_ids"] and not set(ids2) & set(ids)
    stack.assert_intact()
    stack.plex.play(eps[2]["rk"])
    stack.wait_state(eps, "whole", timeout=120)
    stack.assert_intact()
    for f in eps:
        assert S.sha256_file(f["disk"]) == f["sha256"]
    planned = []
    for line in stack.log().splitlines():
        if "plan: promote" in line:
            rk = line.split(" rk=")[1].split()[0]
            if rk not in planned:
                planned.append(rk)
    assert planned == [f["rk"] for f in eps], f"the season was not planned in episode order: {planned}"
    assert stack.leftovers() == []


def test_a_pack_with_no_file_of_one_episode_fails_only_that_row(stack):
    """The pack's NZB holds no file of episode 3. That row is not offloaded and keeps its local
    file; the other three qualify, are offloaded and come back on a play."""
    eps = stack.add_pack(1, n=4, absent=(3,))
    stack.start()
    stack.wait_state([eps[0], eps[1], eps[3]], "offloaded", timeout=150)
    S.wait_until(lambda: "qualify_failed" in kinds(stack, eps[2]), 60,
                 what=lambda: f"the missing episode to be refused\n{stack.log_tail(30)}")
    assert stack.state_of(eps[2]) == "whole"
    ev = [e for e in stack.db_events(eps[2]) if e["kind"] == "qualify_failed"]
    assert "no_exact_nzb" in str(ev[-1]), ev[-1]
    assert not os.path.islink(eps[2]["disk"])
    assert S.sha256_file(eps[2]["disk"]) == eps[2]["sha256"]
    stack.assert_intact()
    stack.plex.play(eps[0]["rk"])
    stack.wait_state([eps[0], eps[1], eps[3]], "whole", timeout=120)
    stack.assert_intact()
    assert stack.state_of(eps[2]) == "whole"
    assert stack.leftovers() == []


def test_a_pack_only_show_has_a_second_pack_as_its_restore_path(stack):
    """No single-episode release exists for the show at all: not for the file, not for its
    restore path. The restore path of every episode is cut out of the second season pack, and
    when the first upload dies the row is still readable from it."""
    eps = stack.add_pack(1, n=3)
    offloaded(stack, *eps)
    for f in eps:
        row = stack.row(f)
        ids, _ = nzb_ids(row["nzb_path"])
        ids2, subs2 = nzb_ids(row["nzb_path2"])
        assert ids2 == f["alt_ids"] and len(subs2) == 1 and "OTHER" in subs2[0]
        assert not set(ids) & set(ids2)
    stack.assert_intact()
    stack.plex.play(eps[0]["rk"])
    stack.wait_state(eps, "whole", timeout=120)
    stack.assert_intact()
    assert stack.leftovers() == []


@pytest.mark.parametrize("played", ["first", "second"])
def test_multi_episode_file_is_one_row_and_plays_from_either_episode(stack, played):
    """One file, named S01E01E02, holds episodes 1 and 2: Sonarr lists both on the same file and
    Plex lists two episodes on it. It is offloaded once, a play of either episode brings it
    back, and the season follows."""
    base = "TV/Show Name/Season 01/Show.Name"
    both = stack.add("both", f"{base}.S01E01E02.1080p.WEB-GRP.mkv", section="TV", kind="episode",
                     show=9, season=1, episode=1)
    rest = [stack.add(f"e{e}", f"{base}.S01E{e:02d}.1080p.WEB-GRP.mkv", section="TV",
                      kind="episode", show=9, season=1, episode=e) for e in (3, 4)]
    twin = dict(both["item"], ratingKey="777", index=2)
    stack.plex.items.append(twin)
    stack.sonarr.episodes[1].append(
        {"id": 90, "seasonNumber": 1, "episodeNumber": 2, "monitored": True,
         "episodeFile": dict(stack.sonarr.episodes[1][0]["episodeFile"])})
    eps = [both] + rest
    offloaded(stack, *eps)
    assert len([r for r in stack.rows() if r["lib_path"] == both["share"]]) == 1
    stack.assert_intact()
    stack.plex.play(both["rk"] if played == "first" else "777")
    stack.wait_state(eps, "whole", timeout=120)
    assert S.sha256_file(both["disk"]) == both["sha256"]
    assert stack.leftovers() == []


def test_a_special_and_the_season_are_separate_groups(stack):
    """Season 00 is its own group. The last episode of season 1 brings season 2 back and does not
    pull the specials; a play of a special then brings the specials back and no season (S03 stays
    offloaded through both plays)."""
    sp = stack.add_season(0, n=2, prefix="Show.Name")
    s1 = stack.add_season(1, n=3)
    s2 = stack.add_season(2, n=3)
    s3 = stack.add_season(3, n=2)  # nothing plays in S02 or S03: S03 must stay offloaded
    offloaded(stack, *(sp + s1 + s2 + s3))
    stack.plex.play(s1[2]["rk"])  # the last episode of S01 brings S02 back
    stack.wait_state(s1 + s2, "whole", timeout=120)
    time.sleep(4)
    assert {stack.state_of(f) for f in sp} == {"offloaded"}, "the season pulled the specials back"
    stack.assert_intact()
    stack.plex.play(sp[0]["rk"])
    stack.wait_state(sp, "whole", timeout=120)
    assert {stack.state_of(f) for f in s1 + s2} == {"whole"}
    time.sleep(4)
    assert {stack.state_of(f) for f in s3} == {"offloaded"}, "a special pulled a season back"
    stack.assert_intact()
    assert stack.leftovers() == []


# ------------------------------------------------------------------ (e) subtitle files next to the video

def write_sidecars(f):
    """External subtitles next to the video, with old mtimes. Returns {path: (bytes, mtime_ns, ino)}."""
    base = os.path.splitext(f["disk"])[0]
    out = {}
    for suffix in (".en.srt", ".forced.en.srt", ".es.ass", ".idx", ".sub"):
        p = base + suffix
        data = (f"1\n00:00:01,000 --> 00:00:02,000\nline {suffix}\n".encode()
                + os.urandom(64))
        with open(p, "wb") as fh:
            fh.write(data)
        os.utime(p, (1_600_000_000, 1_600_000_000))
        ls = os.lstat(p)
        out[p] = (data, ls.st_mtime_ns, ls.st_ino)
    return out


def assert_sidecars_same(side):
    for p, (data, mtime, ino) in side.items():
        assert os.path.isfile(p) and not os.path.islink(p), f"{os.path.basename(p)} is gone"
        ls = os.lstat(p)
        assert (ls.st_mtime_ns, ls.st_ino) == (mtime, ino), f"{os.path.basename(p)} was rewritten"
        with open(p, "rb") as fh:
            assert fh.read() == data, f"{os.path.basename(p)} changed"


def test_subtitle_files_are_untouched_by_offload_and_promote(stack):
    movie = stack.add("m", MOVIE)
    ep = stack.add_season(1, n=1)[0]
    side = {**write_sidecars(movie), **write_sidecars(ep)}
    offloaded(stack, movie, ep)
    assert_sidecars_same(side)
    listing = set(os.listdir(stack.mount))
    assert not [n for n in listing if n.endswith((".srt", ".ass", ".idx", ".sub"))], \
        "tierfs lists a subtitle file"
    assert stack.state_of(movie) == "offloaded"
    stack.assert_intact()
    stack.plex.play(movie["rk"])
    stack.plex.play(ep["rk"])
    stack.wait_state([movie, ep], "whole", timeout=120)
    assert_sidecars_same(side)
    assert S.sha256_file(movie["disk"]) == movie["sha256"]
    assert stack.leftovers() == []


def test_subtitle_files_survive_a_crash_mid_offload(stack):
    f = stack.add("m", MOVIE)
    side = write_sidecars(f)
    stack.start(kill_at="offload.exchanged")
    stack.wait_killed()
    assert_sidecars_same(side)
    stack.start()
    S.wait_until(lambda: stack.state_of(f) == "offloaded", 90, what="the offload to finish")
    assert_sidecars_same(side)
    stack.assert_intact([f])
