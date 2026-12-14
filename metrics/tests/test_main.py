import json

import main as m

NOW = 1_800_000_000.0


def test_missing_sources_skip_cleanly_and_dry_run_prints_shape(tmp_path, capsys):
    env = {"METRICS_DRKIT_DIR": str(tmp_path / "nodrkit"), "METRICS_DOWNLOADS_DIR": str(tmp_path / "nodl"),
           "METRICS_TIERING_DB": str(tmp_path / "no.db")}
    rc = m.run_once(env, str(tmp_path / "state" / "state.json"), True, NOW)
    out = capsys.readouterr().out
    assert rc == 0 and "missing" in out and "source=sab missing: sabnzbd: set SABNZBD_URL" in out
    # a missing release-timing dir is quiet (no "missing" skip): zero points
    # a missing tierfs metrics file is quiet too (tiering down)
    assert json.loads(out[out.index("{"):]) == {"media_release_lag": {"field_keys": [], "points": 0, "tag_keys": []},
                                               "media_tierfs": {"field_keys": [], "points": 0, "tag_keys": []}}
    assert "source=release_lag missing" not in out
    assert not (tmp_path / "state").exists()          # dry run writes nothing


def test_dry_run_reports_counts_and_tag_keys_not_values(tmp_path, capsys, monkeypatch):
    db = tmp_path / "t.db"
    import sqlite3
    d = sqlite3.connect(db)
    d.executescript("CREATE TABLE files (id TEXT, state TEXT, size INTEGER, last_check_ts REAL, last_stat_ok_ts REAL);"
                    "CREATE TABLE events (seq INTEGER PRIMARY KEY, id TEXT, ts REAL, kind TEXT, detail TEXT);"
                    "INSERT INTO files VALUES ('1','offloaded',10,NULL,NULL);")
    d.commit()
    d.close()
    (tmp_path / "grab-sync.tsv").write_text("h" * 40 + "\t1799999000\t/p\n")
    env = {"METRICS_DRKIT_DIR": str(tmp_path), "METRICS_TIERING_DB": str(db),
           "METRICS_DOWNLOADS_DIR": str(tmp_path / "nodl"),
           "METRICS_RELEASE_TIMING_DIR": str(tmp_path / "rt")}
    (tmp_path / "rt").mkdir()
    (tmp_path / "rt" / "20270115.jsonl").write_text(json.dumps(
        {"ts": "2027-01-15T10:00:00Z", "type": "movie", "resolution": "720p", "freeleech": 0, "arr_item_id": 3,
         "grab_minus_publish_s": 9}) + "\n")
    assert m.run_once(env, str(tmp_path / "s" / "state.json"), True, NOW) == 0
    out = capsys.readouterr().out
    rep = json.loads(out[out.index("{"):])
    assert "media_release_lag" in rep and rep["media_release_lag"]["points"] == 1
    assert rep["media_release_lag"]["tag_keys"] == ["freeleech", "resolution", "type"]
    assert rep["media_offload"]["tag_keys"] == ["state"] and rep["media_offload"]["points"] == 2
    assert rep["media_sync"]["points"] == 1 and rep["media_sync"]["tag_keys"] == []
    assert "offloaded" not in json.dumps(rep["media_offload"]["tag_keys"])


def test_once_writes_spool_state_and_flushes(tmp_path, monkeypatch):
    sent = []

    class W:
        def write(self, body):
            sent.append(body)
            return "ok", ""
    monkeypatch.setattr(m, "influx_conf", lambda env: W())
    (tmp_path / "grab-sync.tsv").write_text("h" * 40 + "\t1799999000\t/p\n")
    env = {"METRICS_DRKIT_DIR": str(tmp_path), "METRICS_DOWNLOADS_DIR": str(tmp_path / "x"),
           "METRICS_TIERING_DB": str(tmp_path / "x.db")}
    sp = tmp_path / "st" / "state.json"
    assert m.run_once(env, str(sp), False, NOW) == 0
    assert len(sent) == 1 and sent[0].startswith("media_sync landed=1i ")
    assert json.loads(sp.read_text())["src"]["sync"]["cursor"] == 1799999000
    sent.clear()
    m.run_once(env, str(sp), False, NOW + 1)           # cursor: nothing new, nothing re-sent
    assert sent == []


def test_run_once_without_influx_keeps_points_in_spool(tmp_path):
    (tmp_path / "grab-sync.tsv").write_text("h" * 40 + "\t1799999000\t/p\n")
    env = {"METRICS_DRKIT_DIR": str(tmp_path), "METRICS_DOWNLOADS_DIR": str(tmp_path / "x"),
           "METRICS_TIERING_DB": str(tmp_path / "x.db")}
    m.run_once(env, str(tmp_path / "st" / "state.json"), False, NOW)
    assert len(list((tmp_path / "st" / "spool").glob("*.lp"))) == 1


def test_influx_conf_needs_url_and_token():
    assert m.influx_conf({"INFLUX_URL": "http://h"}) is None
    w = m.influx_conf({"INFLUX_URL": "http://h", "INFLUX_TOKEN": "secret-tok"})
    assert (w.org, w.bucket) == ("home", "metrics") and "secret-tok" not in repr(w)


def test_due_slots():
    assert m.due(None, 60, NOW) and not m.due(NOW, 60, NOW + 1) and m.due(NOW, 60, NOW + 61)


def test_history_state_feeds_sync_join(tmp_path):
    h = "c" * 40
    shared = m.history_view({"history_radarr": {"torrents": {h: ["radarr", 1799990000]}},
                             "history_sonarr": {"torrents": {}}})
    assert shared["history"]["torrents"][h][0] == "radarr"
