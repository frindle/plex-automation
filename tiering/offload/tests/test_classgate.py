import json
import os

from tiering.offload import classgate, formats

CLS = "mkv-hevc-10b-sdr-none-prog-nocc-v1-hd"


def make(tmp_path, allowed="ok", entry=None, is_test=lambda i: False, **over):
    f = tmp_path / "a.mkv"
    f.write_bytes(b"x" * 10)
    st = f.stat()
    cg = classgate.ClassGate([], is_test, str(tmp_path / "allowed.json"), str(tmp_path / "cache.json"),
                             str(tmp_path / "report.json"))
    if allowed == "ok":
        allowed = {"classes": [CLS], "gate": cg.gate}
    if allowed is not None:
        (tmp_path / "allowed.json").write_text(allowed if isinstance(allowed, str) else json.dumps(allowed))
    e = [st.st_size, st.st_mtime_ns, CLS, [["aac", "LC"]], cg.gate, None]
    e = entry(e) if entry else e
    (tmp_path / "cache.json").write_text(json.dumps({str(f): e}))
    (tmp_path / "report.json").write_text(json.dumps([{"id": 1, "class": "as-is"}]))
    cg.refresh()
    row = {"id": 1, "kind": "movie", "state": "whole", "lib_path": str(f), "size": st.st_size, **over}
    return cg, row, f


def test_admits_allowed_class(tmp_path):
    cg, row, _ = make(tmp_path)
    assert cg.ok(row)


def test_broken_or_empty_allowed_file_admits_nothing(tmp_path):
    for bad in (None, "{not json", "[]", {"classes": []}, {"classes": [CLS]}):  # none, broken, wrong type, empty, no gate
        cg, row, _ = make(tmp_path, allowed=bad)
        assert not cg.ok(row)


def test_gate_mismatch_admits_nothing(tmp_path):
    cg, row, _ = make(tmp_path, allowed={"classes": [CLS], "gate": "old"})
    assert not cg.ok(row)


def test_unknown_class_denied(tmp_path):
    cg, row, _ = make(tmp_path, entry=lambda e: [*e[:2], "mkv-av1-8b-sdr-none-prog-nocc-v1-hd", *e[3:]])
    assert not cg.ok(row)


def test_audio_not_proven_denied(tmp_path):
    cg, row, _ = make(tmp_path, entry=lambda e: [*e[:3], [["truehd", None]], *e[4:]])
    assert not cg.ok(row)


def test_stale_mtime_or_gate_refusal_denied(tmp_path):
    cg, row, f = make(tmp_path)
    os.utime(f, ns=(1, 1))
    assert not cg.ok(row)
    cg, row, _ = make(tmp_path, entry=lambda e: [*e[:5], "no GPU rebuild"])
    assert not cg.ok(row)


def test_test_row_adult_and_unlisted_movie_denied(tmp_path):
    cg, row, _ = make(tmp_path, is_test=lambda i: True)
    assert not cg.ok(row)
    cg, row, _ = make(tmp_path)
    assert not cg.ok({**row, "id": 2}) and not cg.ok({**row, "lib_path": row["lib_path"].replace("a.mkv", "adult/a.mkv")})


def test_resume_row_always_admitted(tmp_path):
    cg, row, _ = make(tmp_path, allowed=None)
    assert cg.ok({**row, "state": "offloading"})


def test_fill_classifies_and_gates(tmp_path, monkeypatch):
    cg, row, f = make(tmp_path, entry=lambda e: [*e[:4], None, None])  # facts known, gate not yet asked
    assert not cg.ok(row)
    monkeypatch.setattr(classgate, "rebuild_why", lambda p, c: None)
    assert cg.fill([row]) == 1
    cg.refresh()
    assert cg.ok(row)


def test_audio_why():
    assert formats.audio_why([["aac", "LC"], ["ac3", None]]) is None
    assert formats.audio_why([["eac3", "Dolby Digital Plus + Dolby Atmos"]])
    assert formats.audio_why([["dts", "DTS-HD MA"]])


def test_fill_counts_failures_and_caches_them(tmp_path, monkeypatch):
    cg, _, f = make(tmp_path)
    rows = []
    for i in range(3):
        g = tmp_path / f"b{i}.mkv"
        g.write_bytes(b"y" * 10)
        rows.append({"id": 1, "kind": "movie", "state": "whole", "lib_path": str(g)})
    calls = []
    monkeypatch.setattr(classgate, "facts", lambda p: calls.append(p))  # no video stream
    assert cg.fill(rows, limit=2) == 2 and len(calls) == 2
    cg.fill(rows, limit=2)
    assert len(calls) == 3  # the two failed ones are not probed again


def test_new_entry_waits_one_settle_window(tmp_path):
    now = [1000.0]
    cg, row, _ = make(tmp_path, entry=lambda e: [*e, 1000.0])
    cg.clock = lambda: now[0]
    assert not cg.ok(row)
    now[0] += classgate.SETTLE
    assert cg.ok(row)
