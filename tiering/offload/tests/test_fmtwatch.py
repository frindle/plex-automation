"""New-format alert (fmtwatch) and the gate's words for VC-1."""
import pytest

from tiering.offload import fmtwatch, state as stt
from tiering.offload import stitch as st
from tiering.offload.tests.test_stitch import _track, make_mkv


def _vc1_mkv(p, fourcc=b"WVC1"):
    bih = bytes(16) + fourcc + bytes(20)
    make_mkv(p, tracks_body=_track(1, 1, "V_MS/VFW/FOURCC", w=640, h=360, cp=bih) + _track(2, 2, "A_AC3", ch=6))


def test_vc1_in_matroska_is_refused_with_the_replacement_reason(tmp_path):
    p = str(tmp_path / "a.mkv")
    _vc1_mkv(p)
    assert st.rebuild_blockers(p) == st.VC1_WHY and "replacement release" in st.VC1_WHY


def test_other_vfw_fourcc_keeps_the_plain_reason(tmp_path):
    p = str(tmp_path / "a.mkv")
    _vc1_mkv(p, b"XXXX")
    assert st.rebuild_blockers(p) == "video codec V_MS/VFW/FOURCC"


def test_vc1_wording_for_avi_and_mp4_and_asf(tmp_path):
    assert st._vc1("video codec avi:WVC1") == st.VC1_WHY
    assert st._vc1("video codec mp4:vc-1") == st.VC1_WHY
    assert st._vc1("video codec avi:DIV3") == "video codec avi:DIV3"
    p = tmp_path / "a.wmv"
    p.write_bytes(fmtwatch._ASF + bytes(64))
    assert "replacement release" in st.rebuild_blockers(str(p))


def test_format_key_of_a_matroska_file(tmp_path):
    p = str(tmp_path / "a.mkv")
    _vc1_mkv(p)
    assert fmtwatch.format_key(p) == "mkv|ms-vfw-fourcc-wvc1|a_ac3|none"
    q = tmp_path / "a.wmv"
    q.write_bytes(fmtwatch._ASF + bytes(64))
    assert fmtwatch.format_key(str(q)) == "asf|unparsed"


@pytest.fixture
def rig(tmp_path, monkeypatch):
    db = stt.open_db(str(tmp_path / "s.db"))
    fmt, refuse, alerts = {}, {}, []
    monkeypatch.setattr(fmtwatch, "format_key", lambda p: fmt[p])
    monkeypatch.setattr(fmtwatch, "_later", {})
    rows = []

    def add(id, key, why=None):
        rows.append({"id": id, "lib_path": id})
        fmt[id], refuse[id] = key, why

    calls = []

    def go():
        fmtwatch.run(db, stt, rows, lambda r: r["id"], lambda p: calls.append(p) or refuse[p], lambda *a, **k: alerts.append((a, k)))
    go.refuse, go.calls = refuse, calls
    return add, go, alerts


def test_seeding_is_silent_then_a_new_key_alerts_once(rig):
    add, go, alerts = rig
    add("a", "mkv|vc1|ac3|none", "VC-1")  # in the library already: Penn knows it
    add("b", "mkv|h264|aac|none")
    go()
    assert alerts == []
    add("c", "mkv|vc1|ac3|none", "VC-1")  # same key again
    add("d", "mkv|mpeg2|ac3|none", "video codec V_MPEG2")
    add("e", "mkv|mpeg2|ac3|none", "video codec V_MPEG2")  # a repeat in the same batch
    add("f", "mkv|h265|aac|none")  # new but handled
    go()
    assert alerts == [(("new_format", "mkv|mpeg2|ac3|none"), {"reason": "video codec V_MPEG2"})]
    go()
    assert len(alerts) == 1


def test_the_gate_is_asked_only_for_a_new_key_after_seeding(rig):
    add, go, alerts = rig
    add("a", "mkv|h264|aac|none")
    add("b", "mkv|h264|aac|none")
    go()
    assert go.calls == []  # seeding reads headers only
    add("c", "mkv|h264|aac|none")
    add("d", "mp4|vp9|opus|none", "video codec mp4:vp09")
    go()
    assert go.calls == ["d"] and len(alerts) == 1


def test_a_transient_refusal_does_not_alert(rig):
    add, go, alerts = rig
    add("a", "mkv|h264|aac|none")
    go()
    add("b", "mp4|vp9|opus|none", "unreadable (OSError)")
    add("c", "mp4|av1|opus|none", "no GPU decode (TIERING_QSV, TIERING_HWDEC)")
    go()
    assert alerts == []
    go.refuse["b"] = "video codec mp4:vp09"  # readable now: the retry finds the format reason and alerts
    go()
    assert alerts == [(("new_format", "mp4|vp9|opus|none"), {"reason": "video codec mp4:vp09"})]


def test_seeding_waits_for_a_big_library(rig, monkeypatch):
    add, go, alerts = rig
    monkeypatch.setattr(fmtwatch, "BATCH", 2)
    for i in "abc":
        add(i, "k" + i, "no")
    go()  # two of three seen: still seeding, silent
    go()
    assert alerts == []
    add("d", "kd", "no")
    go()
    assert alerts == [(("new_format", "kd"), {"reason": "no"})]


def test_an_alert_that_fails_is_raised_again(rig, tmp_path):
    """The key was stored as seen before the alert: one that raised (the runner swallows it) was lost for good."""
    add, go, alerts = rig
    add("a", "mkv|h264|aac|none")
    go()
    add("b", "mp4|vp9|opus|none", "video codec mp4:vp09")
    db = stt.open_db(str(tmp_path / "s.db"))
    rows = [{"id": i, "lib_path": i} for i in "ab"]

    def broken(*a, **k):
        raise RuntimeError("database is locked")
    with pytest.raises(RuntimeError):
        fmtwatch.run(db, stt, rows, lambda r: r["id"], lambda p: go.refuse[p], broken)
    go()
    assert alerts == [(("new_format", "mp4|vp9|opus|none"), {"reason": "video codec mp4:vp09"})]


def test_a_file_whose_check_fails_is_not_read_every_pass(rig, monkeypatch):
    """It was read again every pass for good, and BATCH of them at the head kept the rest from being looked at."""
    add, go, alerts = rig
    now = [1000.0]
    monkeypatch.setattr(fmtwatch, "_clock", lambda: now[0])
    monkeypatch.setattr(fmtwatch, "BATCH", 1)
    read = []
    key = fmtwatch.format_key
    monkeypatch.setattr(fmtwatch, "format_key", lambda p: (read.append(p), key(p))[1])
    add("a", "ka")
    go()  # seeded
    add("odd", None)
    add("b", "kb", "no")
    monkeypatch.setattr(fmtwatch, "format_key", lambda p: (read.append(p), {}[p] if p == "odd" else key(p))[1])
    go()
    go()  # the next pass reads it once more
    assert read == ["a", "odd", "odd"] and alerts == []
    go()  # then it waits, and the file behind it gets its turn
    go()
    assert read == ["a", "odd", "odd", "b"] and len(alerts) == 1
    now[0] += fmtwatch.RETRY_S[1] + 1
    go()
    assert read[-1] == "odd" and len(read) == 5


def test_rows_with_no_file_write_nothing(tmp_path, monkeypatch):
    db = stt.open_db(str(tmp_path / "s.db"))
    monkeypatch.setattr(fmtwatch, "format_key", lambda p: "k")
    rows = [{"id": "a", "lib_path": "a"}, {"id": "gone", "lib_path": "gone"}]
    writes = []

    class Counting:
        kv_get = staticmethod(stt.kv_get)

        @staticmethod
        def kv_set(db, k, v):
            writes.append(k)
            stt.kv_set(db, k, v)

    def go():
        fmtwatch.run(db, Counting, rows, lambda r: None if r["id"] == "gone" else r["id"], lambda p: None,
                     lambda *a, **k: None)
    go()
    assert sorted(writes) == sorted([fmtwatch.SEEN, fmtwatch.IDS, fmtwatch.SEEDED])
    del writes[:]
    go()  # "gone" is still to do, every pass: nothing changed, nothing written
    assert writes == []


def test_a_vfw_track_with_no_private_data_has_a_key():
    assert fmtwatch._video({"codec": "V_MS/VFW/FOURCC", "private": None}) == "ms-vfw-fourcc-unknown"
