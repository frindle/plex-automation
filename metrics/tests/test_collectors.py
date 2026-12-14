import json
import os
import sqlite3
import time

import pytest

import collectors as c

NOW = 1_800_000_000.0
HASH = "a" * 40


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def rec(i, kind, t, did=HASH, **data):
    return {"id": i, "eventType": kind, "date": iso(t), "downloadId": did.upper(),
            "quality": {"quality": {"name": "WEBDL-1080p"}},
            "data": {"indexer": "Idx One", "downloadClientName": "Deluge", "protocol": "2", "size": "1000", **data}}


def test_history_join_imported_with_timings():
    st = {}
    g = NOW - 7200
    recs = [rec(1, "grabbed", g, publishedDate=iso(g - 600)), rec(2, "downloadFolderImported", g + 1800)]
    lines = c.process_history("radarr", recs, st, NOW)
    assert len(lines) == 1
    ln = lines[0]
    assert ln.startswith("media_grab,app=radarr,client=Deluge,freeleech=0,indexer=Idx\\ One,outcome=imported,protocol=torrent,"
                         "quality=WEBDL-1080p,resolution=1080p ")
    assert "size_bytes=1000i" in ln and "release_to_grab_min=10.0" in ln and "grab_to_import_min=30.0" in ln
    assert st["last_id"] == 2 and st["pending"] == {} and st["torrents"][HASH] == ["radarr", g]
    ts = int(ln.rsplit(" ", 1)[1])
    assert ts // 1_000_000_000 == int(g) and ts % 1_000_000_000 == c.hash_offset_ns(HASH.upper())


def test_history_timestamp_idempotent_across_runs():
    recs = [rec(1, "grabbed", NOW - 100), rec(2, "downloadFailed", NOW - 50)]
    a = c.process_history("sonarr", recs, {}, NOW)
    b = c.process_history("sonarr", recs, {}, NOW + 10)
    assert a == b and "outcome=failed" in a[0] and "grab_to_import_min" not in a[0]


def test_history_pending_not_written_until_resolved_then_resolves_across_runs():
    st = {}
    assert c.process_history("radarr", [rec(1, "grabbed", NOW - 600)], st, NOW) == []
    assert len(st["pending"]) == 1
    lines = c.process_history("radarr", [rec(2, "downloadFolderImported", NOW - 60)], st, NOW)
    assert len(lines) == 1 and "outcome=imported" in lines[0] and st["pending"] == {}


def test_history_pending_expires_after_14_days():
    st = {}
    old = NOW - 15 * 86400
    lines = c.process_history("radarr", [rec(1, "grabbed", old)], st, NOW)
    assert len(lines) == 1 and "outcome=pending" in lines[0] and st["pending"] == {}


def test_history_season_pack_one_point_and_usenet_protocol():
    nzo = "SABnzbd_nzo_abc123"
    recs = [rec(1, "grabbed", NOW - 900, did=nzo, protocol="1"), rec(2, "grabbed", NOW - 900, did=nzo, protocol="1"),
            rec(3, "downloadFolderImported", NOW - 300, did=nzo)]
    st = {}
    lines = c.process_history("sonarr", recs, st, NOW)
    assert len(lines) == 1 and "protocol=usenet" in lines[0] and st["torrents"] == {}


def test_history_no_titles_hashes_in_tags():
    lines = c.process_history("radarr", [rec(1, "grabbed", NOW - 900), rec(2, "downloadFailed", NOW - 10)], {}, NOW)
    assert HASH not in lines[0] and HASH.upper() not in lines[0]


@pytest.mark.parametrize("flags,want", [
    (1, "1"), (129, "1"), (2, "0"), (256, "0"), (0, "0"), (None, "0"),
    ("1", "1"), ("129", "1"), ("128", "0"), ("512", "0"),
    ("G_Freeleech", "1"), ("G_Freeleech, G_Scene", "1"), ("G_Scene, G_Freeleech", "1"),
    ("G_Freeleech75", "0"), ("G_Freeleech25, G_Scene", "0"), ("G_Scene", "0"), ("", "0"), ("none", "0"),
    ("Freeleech", "1"), ("Internal, Freeleech", "1"), ("Freeleech75", "0"), ("Freeleech25, Scene", "0"), ("Halfleech", "0"),
])
def test_freeleech_forms(flags, want):
    assert c.freeleech_of(flags) == want
    ln = c.process_history("radarr", [rec(1, "grabbed", NOW - 900, indexerFlags=flags),
                                      rec(2, "downloadFailed", NOW - 10)], {}, NOW)[0]
    assert f",freeleech={want}," in ln


def test_freeleech_missing_flags_key():
    ln = c.process_history("sonarr", [rec(1, "grabbed", NOW - 900), rec(2, "downloadFailed", NOW - 10)], {}, NOW)[0]
    assert ",freeleech=0," in ln


@pytest.mark.parametrize("quality,want", [
    ({"quality": {"resolution": 2160, "name": "x"}}, "2160p"),
    ({"quality": {"resolution": 4320}}, "2160p"),
    ({"quality": {"resolution": 1080}}, "1080p"),
    ({"quality": {"resolution": 720}}, "720p"),
    ({"quality": {"resolution": 480}}, "sd"),
    ({"quality": {"resolution": 576}}, "sd"),
    ({"quality": {"resolution": 0, "name": "WEBDL-2160p"}}, "2160p"),
    ({"quality": {"resolution": 0, "name": "Bluray-1080p"}}, "1080p"),
    ({"quality": {"name": "HDTV-720p"}}, "720p"),
    ({"quality": {"resolution": 0, "name": "DVD-480p"}}, "sd"),
    ({"quality": {"resolution": 0, "name": "SDTV-576p"}}, "sd"),
    ({"quality": {"resolution": 0, "name": "Unknown"}}, "unknown"),
    ({"quality": {}}, "unknown"), ({}, "unknown"), (None, "unknown"),
])
def test_resolution_mapping(quality, want):
    assert c.resolution_of(quality) == want


def test_grab_line_old_pending_entry_without_new_keys():
    old = {"t": NOW - 20 * 86400, "app": "radarr", "protocol": "torrent", "indexer": "Idx One", "client": "Deluge",
           "quality": "WEBDL-1080p", "size": 1000, "r2g": None, "did": HASH}
    st = {"last_id": 5, "pending": {HASH: old}, "torrents": {}}
    lines = c.process_history("radarr", [], st, NOW)
    assert len(lines) == 1 and st["pending"] == {}
    assert "resolution=unknown" in lines[0] and "freeleech=unknown" in lines[0] and "outcome=pending" in lines[0]
    out = []
    c.grab_line(old, "imported", 5.0, out)
    assert "resolution=unknown" in out[0] and "freeleech=unknown" in out[0]


def test_protocol_fallbacks():
    assert c.protocol_of({"downloadId": "SABnzbd_nzo_x", "data": {}}) == "usenet"
    assert c.protocol_of({"downloadId": HASH, "data": {}}) == "torrent"
    assert c.protocol_of({"downloadId": "zz", "data": {}}) == "unknown"


def test_fetch_history_stops_at_last_id():
    pages = {1: [{"id": i} for i in range(2000, 1000, -1)], 2: [{"id": i} for i in range(1000, 0, -1)]}
    calls = []

    def get(url, headers=None):
        p = int(url.split("page=")[1].split("&")[0])
        calls.append(p)
        return {"records": pages.get(p, [])}
    got = c.fetch_history("http://x", "k", 1500, get=get)
    assert calls == [1] and len(got) == 500 and min(r["id"] for r in got) == 1501
    got = c.fetch_history("http://x", "k", 0, get=get)
    assert calls[1:] == [1, 2, 3] and len(got) == 2000


def test_arr_state_counts_and_stuck_rules():
    q = [
        {"status": "downloading", "trackedDownloadState": "downloading", "trackedDownloadStatus": "ok",
         "added": iso(NOW - 10)},
        {"status": "completed", "trackedDownloadState": "importPending", "trackedDownloadStatus": "ok",
         "added": iso(NOW - 7200)},
        {"status": "completed", "trackedDownloadState": "importPending", "trackedDownloadStatus": "ok",
         "added": iso(NOW - 60)},
        {"status": "downloading", "trackedDownloadState": "downloading", "trackedDownloadStatus": "warning",
         "added": iso(NOW - 5)},
    ]
    out = c.build_arr_state("sonarr", q, 12, 34, NOW)
    ts = c.slot_ns(NOW, 300)
    assert f"media_arr_state,app=sonarr,state=downloading,status=downloading queue_items=2i {ts}" in out
    assert f"media_arr_state,app=sonarr,state=importpending,status=completed queue_items=2i {ts}" in out
    total = [x for x in out if x.startswith("media_arr_state,app=sonarr ")][0]
    assert "stuck=2i" in total and "missing=12i" in total and "cutoff_unmet=34i" in total and "queue_total=4i" in total


def test_arr_state_empty_queue():
    out = c.build_arr_state("radarr", [], 0, 0, NOW)
    assert len(out) == 1 and "queue_total=0i" in out[0] and "stuck=0i" in out[0]


def test_fetch_arr_state_urls():
    seen = []

    def get(url, headers=None):
        seen.append(url)
        return {"records": [], "totalRecords": 3}
    assert c.fetch_arr_state("http://x", "k", "sonarr", get=get) == ([], 3, 3)
    assert "includeUnknownSeriesItems" in seen[0] and "/wanted/missing" in seen[1] and "/wanted/cutoff" in seen[2]


SAB_Q = {"queue": {"kbpersec": "2048.5", "mbleft": "100.5", "noofslots_total": 4, "paused": False}}
SAB_S = {"status": {"servers": [{"serveractiveconn": 5}, {"serveractiveconn": 3}, {"servername": "x"}]}}


def slot(status, completed, repair=None):
    s = {"status": status, "completed": completed, "stage_log": []}
    if repair:
        s["stage_log"] = [{"name": "Repair", "actions": [repair]}]
    return s


def test_build_sab_fields():
    hist = {"history": {"slots": [slot("Completed", NOW - 10, "Repaired in 3 seconds"), slot("Failed", NOW - 20),
                                  slot("Failed", NOW - 3 * 86400), slot("Completed", NOW - 30, "Repair failed")]}}
    out = c.build_sab(SAB_Q, SAB_S, hist, NOW)
    assert len(out) == 1
    ln = out[0]
    assert ln.startswith("media_sab ") and "speed_bps=2097664i" in ln and "queue_items=4i" in ln
    assert f"queue_bytes={int(100.5 * 1024 * 1024)}i" in ln and "connections=8i" in ln and "paused=0i" in ln
    assert "failed_24h=1i" in ln and "repaired_24h=1i" in ln


def test_build_sab_optional_parts_missing():
    out = c.build_sab(SAB_Q, None, None, NOW)
    assert "connections" not in out[0] and "failed_24h" not in out[0] and "speed_bps" in out[0]
    assert c.build_sab(None, None, None, NOW) == []


def test_build_plex_decisions_and_bandwidth():
    doc = {"MediaContainer": {"Metadata": [
        {"Session": {"bandwidth": 8000}},
        {"Session": {"bandwidth": 4000}, "TranscodeSession": {"videoDecision": "copy", "audioDecision": "transcode"}},
        {"Session": {"bandwidth": 2000}, "TranscodeSession": {"videoDecision": "transcode"}},
        {"Session": {}},
    ]}}
    ln = c.build_plex(doc, NOW)[0]
    for part in ("streams=4i", "direct_play=2i", "direct_stream=1i", "transcode=1i", "bandwidth_kbps=14000i"):
        assert part in ln
    assert "streams=0i" in c.build_plex({"MediaContainer": {"size": 0}}, NOW)[0]


def test_client_lines_name_once_per_hour():
    doc = {"MediaContainer": {"Metadata": [
        {"Player": {"machineIdentifier": "AAA-1", "title": "Den  TV", "product": "Plex for X", "platform": "Roku",
                    "address": "192.0.2.5", "local": True}},
        {"Player": {"machineIdentifier": "AAA-1", "title": "Den TV"}},
        {"Player": {"title": "no id"}}, {}]}}
    seen = {}
    assert c.client_lines(doc, seen, NOW) == [
        "plex client AAA-1 = Den TV (Plex for X, Roku), address 192.0.2.5, local True"]
    assert c.client_lines(doc, seen, NOW + 600) == []
    assert len(c.client_lines(doc, seen, NOW + 3601)) == 1
    assert c.client_lines(None, seen, NOW) == []


def test_parse_ledger_ignores_path_and_bad_lines():
    txt = f"{HASH.upper()}\t1799990000\t/some/path\nbad\n\nxyz\tnotanumber\tp\n"
    assert c.parse_ledger(txt) == [(HASH, 1799990000)]


def test_build_sync_joins_grab_and_deluge():
    land = int(NOW)
    out = c.build_sync([(HASH, land), ("b" * 40, land)], {HASH: ["radarr", NOW - 3600]}, {HASH: NOW - 1800}, NOW)
    assert len(out) == 2
    first = [x for x in out if "app=radarr" in x][0]
    assert "grab_to_land_min=60.0" in first and "complete_to_land_min=30.0" in first and "landed=1i" in first
    other = [x for x in out if "app=" not in x][0]
    assert other.startswith("media_sync landed=1i ") and "grab_to_land_min" not in other
    ts = [int(x.rsplit(" ", 1)[1]) for x in out]
    assert ts[0] != ts[1] and all(t // 1_000_000_000 == land for t in ts)
    assert HASH not in first


def test_folder_name_filter():
    for ok in ("Complete", "Incomplete", "watch-hold", "Torrents"):
        assert c.folder_ok(ok)
    for bad in ("Movie.Name.2020.1080p.WEB", "Show S01E02", "Some Title 1999", "a" * 40, "x.y", ".hidden"):
        assert not c.folder_ok(bad)


def test_folder_sizes_walk_and_build(tmp_path):
    (tmp_path / "Complete" / "sub").mkdir(parents=True)
    (tmp_path / "Complete" / "sub" / "f").write_bytes(b"x" * 100)
    (tmp_path / "Complete" / "g").write_bytes(b"y" * 20)
    (tmp_path / "Incomplete").mkdir()
    (tmp_path / "Some.Release.2020.1080p").mkdir()
    sizes = c.fetch_folder_sizes(str(tmp_path), 30)
    assert sorted(sizes) == ["Complete", "Incomplete"] and sizes["Complete"] == (120, 2, True)
    out = c.build_folder_sizes(sizes, NOW)
    assert any(x.startswith("media_sync,folder=Complete files=2i,partial=0i,size_bytes=120i ") for x in out)
    assert all("Release" not in x for x in out)


def test_dir_size_deadline_marks_partial(tmp_path):
    (tmp_path / "f").write_bytes(b"x")
    assert c.dir_size(str(tmp_path), time.monotonic() - 1)[2] is False


def make_db(path, wal=False):
    db = sqlite3.connect(path)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""CREATE TABLE files (id TEXT PRIMARY KEY, state TEXT, size INTEGER, last_check_ts REAL,
                                            last_stat_ok_ts REAL);
                        CREATE TABLE events (seq INTEGER PRIMARY KEY, id TEXT, ts REAL, kind TEXT, detail TEXT);""")
    db.executemany("INSERT INTO files VALUES (?,?,?,?,?)",
                   [("1", "offloaded", 2_000_000_000, NOW - 100, NOW - 50), ("2", "offloaded", 1_000_000_000, NOW - 300, NOW - 20),
                    ("3", "whole", 5, None, None), ("4", "failed", 7, None, None)])
    rep = [{"encoder": "hevc_nvenc", "x_realtime": 3.5}, {"encoder": "libx265", "x_realtime": 0.8},
           {"encoder": "weird", "x_realtime": None}]
    db.execute("INSERT INTO events (id, ts, kind, detail) VALUES ('x', ?, 'stitched', ?)",
               (NOW - 30, json.dumps({"report": rep})))
    db.execute("INSERT INTO events (id, ts, kind, detail) VALUES ('x', ?, 'stitched', 'not json')", (NOW - 31,))
    db.executemany("INSERT INTO events (id, ts, kind, detail) VALUES ('x', ?, ?, '{}')",
                   [(NOW - 10, "restore_done"), (NOW - 5 * 86400, "restore_done"), (NOW - 20, "bad_chunk"),
                    (NOW - 3, "redownload_requested"), (NOW - 99, "promoted")])
    db.commit()
    db.close()


@pytest.mark.parametrize("wal", [False, True])
def test_read_and_build_offload(tmp_path, wal):
    p = tmp_path / "t.db"
    make_db(str(p), wal)
    data = c.read_offload(p, NOW)
    assert data["states"] == {"offloaded": 2, "whole": 1, "failed": 1}
    out = c.build_offload(data, NOW)
    assert f"media_offload,state=offloaded files=2i {c.slot_ns(NOW, 900)}" in out
    tot = [x for x in out if x.startswith("media_offload ")][0]
    for part in ("offloaded_gb=3.0", "restore_count=2i", "restore_24h=1i", "redownload_count=1i",
                 "stream_fail_count=1i", "stream_fail_24h=1i", "promoted_24h=1i", "stitched_24h=2i", "failed_24h=0i",
                 "check_age_s=300.0", "stat_ok_age_s=50.0", "stitch_min_x_realtime_24h=0.8", "free_gb="):
        assert part in tot
    assert f"media_offload,state=offloaded files=2i,gb=3.0 {c.slot_ns(NOW, 900)}" in out
    ts = c.slot_ns(NOW, 900)
    assert f"media_offload,encoder=nvenc stitch_pieces_24h=1i {ts}" in out
    assert f"media_offload,encoder=other stitch_pieces_24h=1i {ts}" in out


def test_read_offload_is_read_only(tmp_path):
    p = tmp_path / "t.db"
    make_db(str(p))
    before = os.stat(p).st_mtime_ns
    c.read_offload(p, NOW)
    assert os.stat(p).st_mtime_ns == before


def test_read_offload_unreadable_raises(tmp_path):
    (tmp_path / "bad.db").write_bytes(b"not a database at all" * 10)
    with pytest.raises(RuntimeError):
        c.read_offload(tmp_path / "bad.db", NOW)


def test_tagval_sanitises():
    assert c.tagval("NZB Geek, (x)=1") == "NZB Geek (x)1"
    assert c.tagval(None) == "unknown" and c.tagval("") == "unknown"
    assert len(c.tagval("a" * 100)) == 40


def test_require_names_vars_only():
    with pytest.raises(c.SourceMissing) as e:
        c.require({}, "radarr", "A_URL", "B_URL")
    assert "A_URL or B_URL" in str(e.value)
    assert c.require({"B_URL": " http://h "}, "radarr", "A_URL", "B_URL") == "http://h"


# ---- media_release_lag
def lag_row(**kw):
    r = {"ts": "2027-01-15T10:00:00Z", "type": "movie", "resolution": "1080p", "freeleech": 1, "arr_item_id": 42,
         "on_usenet_same_res": True, "on_usenet_any_res": True, "lag_s": 60, "lag_any_res_s": 30,
         "usenet_minus_grab_s": -5, "grab_minus_publish_s": 120}
    r.update(kw)
    return json.dumps(r)


def test_release_lag_row_and_bad_lines(tmp_path):
    (tmp_path / "20270115.jsonl").write_text(
        lag_row() + "\nnot json\n" + json.dumps({"type": "movie", "grab_minus_publish_s": 1}) + "\n"
        + json.dumps({"ts": "2027-01-15T10:00:00Z"}) + "\n")
    (tmp_path / "notes.jsonl").write_text(lag_row())
    lines, seen, bad = c.read_release_lag(str(tmp_path), {})
    assert bad == 3 and len(lines) == 1 and list(seen) == ["20270115.jsonl"]
    ln = lines[0]
    assert ln.startswith("media_release_lag,freeleech=1,resolution=1080p,type=movie ")
    assert "arr_item_id=42i" in ln and "lag_s=60i" in ln and "on_usenet_same_res=1i" in ln
    assert "arr_item_id" not in ln.split(" ")[0]


def test_release_lag_null_lags_omitted_and_unknown_tags(tmp_path):
    (tmp_path / "20270115.jsonl").write_text(lag_row(
        lag_s=None, lag_any_res_s=None, usenet_minus_grab_s=None, on_usenet_same_res=False,
        resolution="4k", type="clip", freeleech=2) + "\n")
    lines, _, bad = c.read_release_lag(str(tmp_path), {})
    assert bad == 0 and len(lines) == 1
    ln = lines[0]
    assert ln.startswith("media_release_lag,freeleech=unknown,resolution=unknown,type=unknown ")
    assert "lag_s" not in ln and "lag_any_res_s" not in ln and "usenet_minus_grab_s" not in ln
    assert "on_usenet_same_res=0i" in ln and "grab_minus_publish_s=120i" in ln


def test_release_lag_same_second_distinct_and_idempotent(tmp_path):
    (tmp_path / "20270115.jsonl").write_text(lag_row(arr_item_id=1) + "\n" + lag_row(arr_item_id=2) + "\n")
    a, _, _ = c.read_release_lag(str(tmp_path), {})
    b, _, _ = c.read_release_lag(str(tmp_path), {})
    assert a == b and len({x.rsplit(" ", 1)[1] for x in a}) == 2


def test_release_lag_changed_then_unchanged(tmp_path):
    f = tmp_path / "20270115.jsonl"
    f.write_text(lag_row() + "\n")
    lines, seen, _ = c.read_release_lag(str(tmp_path), {})
    assert len(lines) == 1
    lines, seen2, _ = c.read_release_lag(str(tmp_path), seen)
    assert lines == [] and seen2 == seen
    f.write_text(lag_row() + "\n" + lag_row(arr_item_id=7) + "\n")
    lines, seen3, _ = c.read_release_lag(str(tmp_path), seen2)
    assert len(lines) == 2 and seen3 != seen2


def test_release_lag_missing_dir_quiet(tmp_path):
    assert c.read_release_lag(str(tmp_path / "nope"), {"x": [1, 2]}) == ([], {"x": [1, 2]}, 0)


PROM = """# TYPE tierfs_manifests gauge
tierfs_manifests 4
tierfs_wait_reads_total 7
tierfs_bg_budget_left_bytes 123
# TYPE tierfs_wait_seconds histogram
tierfs_wait_seconds_bucket{le="0.5"} 2
tierfs_wait_seconds_bucket{le="1"} 3
tierfs_wait_seconds_bucket{le="5"} 5
tierfs_wait_seconds_bucket{le="+Inf"} 7
tierfs_wait_seconds_sum 40.5
tierfs_wait_seconds_count 7
tierfs_remote_ttfb_seconds_bucket{le="1"} 9
tierfs_remote_ttfb_seconds_bucket{le="+Inf"} 10
tierfs_remote_ttfb_seconds_sum 2.5
tierfs_remote_ttfb_seconds_count 10
garbage line
"""


def test_build_tierfs_fields():
    (ln,) = c.build_tierfs(PROM, NOW)
    for part in ("manifests=4i", "wait_reads_total=7i", "bg_budget_left_bytes=123i", "wait_count=7i",
                 "wait_sum_s=40.5", "wait_over_1s=4i", "wait_over_5s=2i", "ttfb_count=10i", "ttfb_sum_s=2.5"):
        assert part in ln
    assert ln.startswith("media_tierfs ") and ln.endswith(f" {c.slot_ns(NOW, 60)}")
    assert "bucket" not in ln


def test_read_tierfs_skips_missing_and_stale(tmp_path):
    p = tmp_path / "tierfs-metrics.prom"
    assert c.read_tierfs(str(p), NOW) is None
    p.write_text(PROM)
    os.utime(p, (NOW - 301, NOW - 301))
    assert c.read_tierfs(str(p), NOW) is None
    os.utime(p, (NOW - 10, NOW - 10))
    assert c.read_tierfs(str(p), NOW) == PROM
