"""AltMount not answering the import is 'try later', not a failed qualify.

12-01: AltMount restarted at 03:15 and its SABnzbd API refused connections after. The try row's
03:35 qualify got past the NZB and stopped at the import with a plain AltMountError, which was
logged as import_failed and cost the row the night. Now an import AltMount did not answer is
import_unsure, tried again later the same night like nzb_unsure, and an AltMount still not
answering on the last try alerts once a night. AltMount saying the import failed stays
import_failed."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from test_qualify import APIKEY, World  # noqa: E402
from test_runner_contract import Rig  # noqa: E402
from tiering.offload import altmount as am  # noqa: E402
from tiering.offload import newznab as nz  # noqa: E402
from tiering.offload import nntp_stat as ns  # noqa: E402
from tiering.offload import qualify as q  # noqa: E402
from tiering.offload import runner  # noqa: E402
from tiering.offload import state as st  # noqa: E402


def _qualify_with_importer(w, importer):
    reader = am.WebDavReader(w.dav.url, "u", "p")
    ix = nz.NewznabClient([nz.Indexer("one", w.nz.url, "nzkey")], min_interval=0, grab_interval=0)
    p, s = ns.Checker(w.prim.cfg()), ns.Checker(w.sec.cfg())
    try:
        return q.qualify(w.row, reader=reader, importer=importer, indexers=ix,
                         stat_primary=p, stat_secondary=s, archive_dir=w.archive)
    finally:
        p.close()
        s.close()


def test_altmount_refusing_connections_is_import_unsure(tmp_path):
    w = World(tmp_path)
    try:
        # nothing listens on port 9: the import's first request is refused
        importer = am.ImportClient("http://127.0.0.1:9", APIKEY, mount_path="/mnt/am",
                                   poll_interval=0, sleep=lambda s: None, http_timeout=2)
        r = _qualify_with_importer(w, importer)
    finally:
        w.close()
    assert r.reasons == ["import_unsure"], r.reasons
    assert r.steps["import"] == {"ok": False, "why": "altmount unreachable", "error": "AltMountError"}
    assert r.steps["nzb"]["ok"] is True, "the NZB step passed first"


def test_altmount_saying_failed_is_still_import_failed(tmp_path):
    w = World(tmp_path)
    try:
        w.am.fail, w.am.fail_message = True, "no media files found"
        r = w.run()
    finally:
        w.close()
    assert r.reasons == ["altmount_suspect"]  # AltMount answered: not import_unsure
    assert r.steps["import"]["error"] == "ImportFailed"


def _rig(tmp_path, monkeypatch, result):
    rig = Rig(tmp_path, monkeypatch)
    lib = tmp_path / "movie.mkv"
    lib.write_bytes(b"x" * 64)
    row = {"id": "d" * 16, "state": "whole", "lib_path": str(lib), "size": 64,
           "release_name": "Movie.2020.1080p.BluRay.x264-GRP", "title": "Movie", "year": 2020,
           "sha256": "x", "play_ms": 2 * 3600 * 1000}
    st.upsert(rig.db, row)
    calls = []

    def qual(r):
        calls.append(r["id"])
        return result

    rig.deps.qualify = qual
    rig.deps.demote = lambda *a: (_ for _ in ()).throw(AssertionError("no demote"))
    rig.runner.disk[row["id"]] = str(lib)
    return rig, row["id"], calls


def _alerts(rig):
    try:
        with open(rig.cfg.alerts) as fh:
            return [json.loads(x) for x in fh if x.strip()]
    except FileNotFoundError:
        return []


def _run_all_tries(rig, id):
    r = rig.runner
    now = rig.clock()
    for _ in range(runner.UNSURE_TRIES):
        r._demote_one(rig.db, id, now)
        nb = r.unsure_retry[id][2]
        if nb:
            now = nb
            rig.clock.t = now
    return r._tonight(now)


def test_import_unsure_is_retried_then_alerts_once(tmp_path, monkeypatch):
    res = q.QualifyResult(False, ["import_unsure"], {},
                          {"import": {"ok": False, "why": "altmount unreachable", "error": "AltMountError"}})
    rig, id, calls = _rig(tmp_path, monkeypatch, res)
    try:
        n = _run_all_tries(rig, id)
        assert len(calls) == runner.UNSURE_TRIES, "tried again the same night"
        assert id in n["tried"], "after the last try the row waits for the next night"
        al = [a for a in _alerts(rig) if a["kind"] == "altmount_unreachable"]
        assert len(al) == 1 and al[0]["tries"] == runner.UNSURE_TRIES
        assert not [e for e in st.events(rig.db) if e["kind"] == "qualify_failed"]
        rig.runner._retry_unsure(n, id, res, rig.clock())  # gives up again the same night: no second alert
        assert len([a for a in _alerts(rig) if a["kind"] == "altmount_unreachable"]) == 1
    finally:
        rig.close()


def test_indexer_unsure_does_not_alert_altmount(tmp_path, monkeypatch):
    res = q.QualifyResult(False, ["nzb_unsure"], {}, {"nzb": {"ok": False, "why": "indexers failed"}})
    rig, id, calls = _rig(tmp_path, monkeypatch, res)
    try:
        _run_all_tries(rig, id)
        assert len(calls) == runner.UNSURE_TRIES
        assert not [a for a in _alerts(rig) if a["kind"] == "altmount_unreachable"]
    finally:
        rig.close()


def test_import_failed_is_not_retried_the_same_night(tmp_path, monkeypatch):
    res = q.QualifyResult(False, ["import_failed"], {}, {"import": {"ok": False, "error": "ImportFailed"}})
    rig, id, calls = _rig(tmp_path, monkeypatch, res)
    try:
        now = rig.clock()
        rig.runner._demote_one(rig.db, id, now)
        assert calls == [id]
        assert id in rig.runner._tonight(now)["tried"]
        assert id not in rig.runner.unsure_retry
        assert [e for e in st.events(rig.db) if e["kind"] == "qualify_failed"]
    finally:
        rig.close()


def _slow_search():
    return q.QualifyResult(False, ["restore_check_unsure"], {}, {"restore": {"ok": False, "why": "restore search slow"}})


def test_a_cut_restore_search_is_tried_once_more_the_same_night_and_no_third_time(tmp_path, monkeypatch):
    rig, id, calls = _rig(tmp_path, monkeypatch, _slow_search())
    try:
        r, now = rig.runner, rig.clock()
        r._demote_one(rig.db, id, now)
        nb = r.unsure_retry[id][2]
        assert nb == now + runner.UNSURE_RETRY and id not in r._tonight(now)["tried"], "one more try tonight"
        r._demote_one(rig.db, id, nb)
        n = r._tonight(nb)
        assert len(calls) == 2 and r.unsure_retry[id][2] == 0.0 and id in n["tried"], "a second cut: the next night"
        assert not n.get("indexers_hold"), "the other rows are not held"
        assert not _alerts(rig), "no AltMount alert"
    finally:
        rig.close()


def test_other_restore_check_unsure_is_not_retried(tmp_path, monkeypatch):
    res = q.QualifyResult(False, ["restore_check_unsure"], {}, {"restore": {"ok": False, "why": "indexers failed"}})
    rig, id, calls = _rig(tmp_path, monkeypatch, res)
    try:
        rig.runner._demote_one(rig.db, id, rig.clock())
        assert id not in rig.runner.unsure_retry
    finally:
        rig.close()
