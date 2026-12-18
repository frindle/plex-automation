"""Scenarios 3 and 10 of SCENARIOS.md, and the size of the part that stays local."""
import hashlib
import os
import shutil
import subprocess
import sys
import threading

import pytest

import stack as S

HERE = os.path.dirname(os.path.abspath(__file__))
MOVIES = [f"Movies/Film {c} (200{i})/Film.{c}.200{i}.1080p.WEB-GRP.mkv"
          for i, c in enumerate("ABCD", 1)]


def test_a_fifth_of_the_file_stays_local_at_the_front(stack):
    """The head that stays on disk is 20% of the file, rounded up to a whole chunk, for a file
    where 20 % is less than 20 minutes of play (a 60-minute one)."""
    f = stack.add("m", MOVIES[0], size=120 * S.MIB, minutes=60)
    stack.start()
    stack.wait_state(f, "offloaded", timeout=120)
    row = stack.row(f)
    fifth = f["size"] // 5
    assert fifth <= row["head_len"] < fifth + S.CHUNK, row["head_len"]
    kept = row["head_len"] + row["tail_len"]
    assert abs(os.lstat(row["stub_path"]).st_blocks * 512 - kept) <= 2 * S.MIB
    stack.assert_intact()


def test_head_is_twenty_percent_or_twenty_minutes_whichever_is_less(stack):
    """The head holds the smaller of 20 % of the file and 20 minutes of play, by Plex's play
    time, else the one the arr measured from the file: a 45-minute file keeps 20 % of itself
    (9 minutes), a 120-minute one Plex has no time for keeps 20/120. Under 30 minutes (a
    half-hour show), or with no play time from either, a file stays whole."""
    mid = stack.add("mid", MOVIES[1], size=90 * S.MIB, minutes=45)
    short = stack.add("short", MOVIES[2], size=60 * S.MIB, minutes=25, arr_minutes=60)
    unknown = stack.add("unknown", MOVIES[3], size=60 * S.MIB, minutes=None)
    by_arr = stack.add("by_arr", MOVIES[0], size=120 * S.MIB, minutes=None, arr_minutes=120)
    stack.start()
    stack.wait_state([mid, by_arr], "offloaded", timeout=120)
    for f, num, den in ((mid, 20, 100), (by_arr, 20, 120)):
        want = -(-f["size"] * num // den)
        assert want <= stack.row(f)["head_len"] < want + S.CHUNK, (f["key"], want)
    S.wait_until(lambda: "demotes skipped by the head rule" in stack.log(), 60,
                 what="the head rule to skip the short and the unknown file")
    log = stack.log()
    assert "under 30 minutes of play 1" in log and "no play time from Plex or the arr" in log
    assert stack.state_of(short) == "whole" and stack.state_of(unknown) == "whole"
    assert not os.path.islink(short["disk"]) and not os.path.islink(unknown["disk"])
    stack.assert_intact()


def test_sync_of_one_episode_brings_the_season_back(stack):
    """Scenario 3: a download of one offloaded episode has no Plex session. The
    reader gets the right bytes and the whole season comes back."""
    season = stack.add_season(1, n=4)
    stack.start()
    stack.wait_state(season, "offloaded", timeout=120)
    assert stack.player_read(season[1], timeout=30) == season[1]["sha256"]
    stack.wait_state(season, "whole", timeout=120)
    stack.assert_intact()
    assert stack.leftovers() == []


def test_four_files_read_at_once(stack):
    """Scenario 10: four offloaded files are opened by players at the same moment.
    Every reader gets its own file's bytes and every file ends whole."""
    fs = [stack.add(f"m{i}", rel) for i, rel in enumerate(MOVIES)]
    stack.start()
    stack.wait_state(fs, "offloaded", timeout=120)
    got = {}

    def read(f):
        try:
            got[f["key"]] = stack.player_read(f, timeout=60)
        except OSError as e:
            got[f["key"]] = f"error: {e}"

    ts = [threading.Thread(target=read, args=(f,)) for f in fs]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert got == {f["key"]: f["sha256"] for f in fs}
    stack.wait_state(fs, "whole", timeout=60)
    assert stack.leftovers() == []


def _share_download(stack, f, monkeypatch):
    """Download file f through the media-share route, as the Flask app serves it: its
    library is the stack's library, TIERFS_MOUNT is the stack's mount, and the file is
    read through the library symlink. Returns the sha256 of the body; a Range request
    must answer 206 with the same bytes as the tail of the file."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
    flask = pytest.importorskip("flask")
    import media_share as ms
    monkeypatch.setenv("TIERFS_MOUNT", stack.mount)
    monkeypatch.delenv("SHARE_OFFLOAD_ROOTS", raising=False)
    monkeypatch.setitem(ms.LIBRARIES, "movies", os.path.join(stack.disks[0], "Media"))
    monkeypatch.setattr(ms, "_require_auth", lambda: ("admin", None))
    monkeypatch.setattr(ms, "_is_admin", lambda e: True)
    app = flask.Flask("e2e-share")
    app.register_blueprint(ms.share_bp)
    c = app.test_client()
    r = c.get("/share/download/movies", query_string={"path": f["rel"]})
    assert r.status_code == 200, r.data[:200]
    got = hashlib.sha256(r.data).hexdigest()
    r2 = c.get("/share/download/movies", query_string={"path": f["rel"]},
               headers={"Range": f"bytes={f['size'] - 1000}-"})
    assert r2.status_code == 206 and len(r2.data) == 1000
    return got


def test_two_downloads_and_a_stream_at_once(stack, monkeypatch):
    """Two downloads of one offloaded file and a play of another run at the same moment.
    The media-share download goes through the Flask /share/download route (safe_join and
    send_file, Range included); with a real mount the sync is a binary named 'Plex
    Transcoder' reading the file for a client, as a mobile sync does. Each reader gets its
    file's bytes, a want event is written, and both files end whole, so the rest of every
    download came from local disk."""
    a, b = (stack.add(f"d{i}", rel) for i, rel in enumerate(MOVIES[:2]))
    stack.start()
    stack.wait_state([a, b], "offloaded", timeout=120)
    got, lock = [], threading.Lock()
    tx = None
    if stack.real and shutil.which("ffmpeg"):
        # ffmpeg under the name "Plex Transcoder", with a command line that is no analysis
        # job (any other muxer): tierfs treats it as a client or sync conversion. Raw
        # bytes in, the same raw bytes out, so the output is checked against the source.
        tx = os.path.join(stack._dir("bin"), "Plex Transcoder")
        shutil.copy(shutil.which("ffmpeg"), tx)
        os.chmod(tx, 0o755)
    out = stack._dir("transcode")

    def share():
        return _share_download(stack, a, monkeypatch) if stack.real else stack.player_read(a, timeout=60)

    def sync():
        if not tx:
            return stack.player_read(a, timeout=60)
        dst = os.path.join(out, "sync.bin")
        with open(dst, "wb") as fh:
            r = subprocess.run([tx, "-nostdin", "-loglevel", "error", "-f", "u8", "-i", a["disk"],
                                "-c", "copy", "-f", "u8", "-y", dst],
                               stdout=fh, stderr=subprocess.PIPE, timeout=300)
        if r.returncode != 0:
            raise OSError(r.stderr.decode(errors="replace")[-300:])
        return S.sha256_file(dst)

    def read(tag, fn, f):
        try:
            v = fn()
        except OSError as e:
            v = f"error: {e}"
        with lock:
            got.append((tag, f["key"], v))

    ts = [threading.Thread(target=read, args=("sync", sync, a)),
          threading.Thread(target=read, args=("share", share, a)),
          threading.Thread(target=read, args=("stream", lambda: stack.player_read(b, timeout=60), b))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(got) == sorted([("sync", a["key"], a["sha256"]), ("share", a["key"], a["sha256"]),
                                  ("stream", b["key"], b["sha256"])])
    for f in (a, b):
        id = stack.row(f)["id"]
        assert [e for e in stack.tierfs_events("want") if e["id"] == id], f"{f['key']}: no want event"
    stack.wait_state([a, b], "whole", timeout=60)
    stack.assert_intact()
    assert stack.leftovers() == []


# ------------------------------------------------------------------ the twin

def twin_offloaded(stack, **over):
    """One file with a twin, offloaded. Returns the file, its row, and the local path of
    the copy the row reads first."""
    f = stack.add("m", MOVIES[0], twin=True)
    stack.start(**over)
    stack.wait_state(f, "offloaded", timeout=120)
    row = stack.row(f)
    assert row["twin_remote_path"] and row["twin_nzb_path"], "qualify kept no twin"
    assert row["twin_remote_path"] != row["remote_path"]
    assert row["twin_nzb_path"] != row["nzb_path"]
    return f, row, row["remote_path"].lstrip("/")


def test_the_upload_is_gone_and_the_twin_serves_the_player(stack):
    """The first copy is gone (every read a 404). The player still gets every byte, and
    the file comes back whole from the twin, inside the retry time of one copy."""
    f, row, first = twin_offloaded(stack, TIERING_PROMOTE_SWITCH_S=1)
    os.rename(os.path.join(stack.remote, first), os.path.join(stack.remote, first) + ".gone")
    assert stack.player_read(f, timeout=60) == f["sha256"]
    stack.wait_state(f, "whole", timeout=60)
    assert not os.path.islink(f["disk"])
    stack.assert_intact()
    assert stack.leftovers() == []


def test_bad_bytes_on_the_upload_come_from_the_twin(stack):
    """Scenario 4 with a twin: one chunk of the first copy is zeros. That chunk is read
    from the twin, and the file ends whole instead of failed."""
    f, row, first = twin_offloaded(stack)
    bad = row["head_len"] + S.CHUNK
    stack.zero(f, bad, bad + S.CHUNK, rel=first)
    assert stack.player_read(f, timeout=60) == f["sha256"]
    stack.wait_state(f, "whole", timeout=60)
    stack.assert_intact()
    assert not any(a.get("kind") in ("promote_failed", "bad_chunk") for a in stack.alerts())
