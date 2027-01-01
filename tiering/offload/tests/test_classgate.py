import json
import os
import subprocess
import time

import pytest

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
    e = [st.st_size, st.st_mtime_ns, CLS, [["aac", "LC"]], cg.gate, None, 0.0]
    e = entry(e) if entry else e
    (tmp_path / "cache.json").write_text(json.dumps({str(f): e}))
    (tmp_path / "report.json").write_text(json.dumps([{"id": 1, "class": "as-is"}]))
    cg.refresh()
    cg.disk[str(f)] = str(f)  # as after a fill()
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


def test_resume_row_needs_only_its_facts_from_before_the_swap(tmp_path):
    cg, row, f = make(tmp_path, allowed=None)
    f.unlink()
    f.symlink_to("/mnt/tierfs/1.mkv")  # swapped already, the punch still to come
    row["state"] = "offloading"
    assert cg.ok(row)
    for bad in ({}, {str(f): [1, 1, CLS, [["aac", "LC"]], cg.gate, "no GPU rebuild", 0.0]},  # never seen, refused,
                {str(f): [1, 1, CLS, [["aac", "LC"]], None, None, 0.0]}):  # gate not asked
        cg.cache, keep = bad, cg.cache
        assert not cg.ok(row)
        cg.cache = keep
    cg.is_test = lambda i: True
    assert not cg.ok(row), "a test's half-done row is its setup's business"


def test_fill_classifies_and_gates(tmp_path, monkeypatch):
    cg, row, f = make(tmp_path, entry=lambda e: [*e[:4], None, None])  # a job's entry: facts known, gate not yet asked
    assert not cg.ok(row)
    monkeypatch.setattr(classgate, "rebuild_why", lambda p, c: None)
    assert cg.fill([row]) == 1
    cg.refresh()
    assert not cg.ok(row), "not settled yet"
    cg.clock = lambda: time.time() + classgate.SETTLE + 1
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


def _unclassed(tmp_path, name):
    g = tmp_path / name
    g.write_bytes(b"y" * 10)
    return {"id": 2, "kind": "episode", "state": "whole", "lib_path": str(g)}


def test_a_file_with_no_entry_is_classed_before_others_are_gated_again(tmp_path, monkeypatch):
    cg, row, f = make(tmp_path, entry=lambda e: [*e[:4], "another deploy", None, 0.0], kind="episode")
    new, calls = _unclassed(tmp_path, "b.mkv"), []
    monkeypatch.setattr(classgate, "facts", lambda p: calls.append(p) or (CLS, []))
    monkeypatch.setattr(classgate, "rebuild_why", lambda p, c: None)
    assert cg.fill([row, new], limit=1) == 1 and calls == [new["lib_path"]]
    # movies stay first: a movie is gated again before an episode gets its class
    assert cg.fill([_unclassed(tmp_path, "c.mkv"), {**row, "kind": "movie"}], limit=1) == 1
    assert len(calls) == 1 and cg.cache[str(f)][4] == cg.gate


def test_a_closed_gate_still_classes_a_file_and_leaves_the_rebuild_gate_for_later(tmp_path, monkeypatch):
    cg, _, _ = make(tmp_path, allowed={"classes": [CLS], "gate": "another deploy"})
    new, gated = _unclassed(tmp_path, "b.mkv"), []
    monkeypatch.setattr(classgate, "facts", lambda p: (CLS, []))
    monkeypatch.setattr(classgate, "rebuild_why", lambda p, c: gated.append(p))
    assert cg.fill([new]) == 1 and cg.cache[new["lib_path"]][2:6] == [CLS, [], None, None] and not gated
    cg.refresh()
    assert not cg.ok(new)


def test_new_entry_waits_one_settle_window(tmp_path):
    now = [1000.0]
    cg, row, _ = make(tmp_path, entry=lambda e: [*e[:6], 1000.0])
    cg.clock = lambda: now[0]
    assert not cg.ok(row)
    now[0] += classgate.SETTLE
    assert cg.ok(row)


def test_an_error_is_tried_again_later_and_not_cached(tmp_path, monkeypatch):
    cg, _, _ = make(tmp_path)
    g = tmp_path / "b.mkv"
    g.write_bytes(b"y" * 10)
    now, calls = [1000.0], []
    cg.clock = lambda: now[0]

    def busy(p):
        calls.append(p)
        raise OSError("busy")
    monkeypatch.setattr(classgate, "facts", busy)
    rows = [{"id": 1, "kind": "movie", "state": "whole", "lib_path": str(g)}]
    cg.fill(rows)
    cg.fill(rows)
    assert len(calls) == 1 and str(g) not in cg.cache
    now[0] += classgate.RETRY
    cg.fill(rows)
    assert len(calls) == 2


def test_a_refusal_of_a_busy_gpu_is_asked_again_later(tmp_path, monkeypatch):
    cg, _, _ = make(tmp_path)
    g = tmp_path / "b.mkv"
    g.write_bytes(b"y" * 10)
    now, whys = [1000.0], ["no GPU encoder opens hevc yuv420p10le (x)", None]
    cg.clock = lambda: now[0]
    monkeypatch.setattr(classgate, "facts", lambda p: (next(iter(cg.allowed["classes"])), [["ac3", ""]]))
    monkeypatch.setattr(classgate, "rebuild_why", lambda p, c: whys.pop(0))
    rows = [{"id": 1, "kind": "movie", "state": "whole", "lib_path": str(g)}]
    cg.fill(rows)
    cg.fill(rows)
    assert cg.cache[str(g)][4] is None and len(whys) == 1
    now[0] += classgate.RETRY
    cg.fill(rows)
    assert cg.cache[str(g)][4:6] == [cg.gate, None]


def test_a_failed_ffprobe_is_an_error_not_a_file_without_video(monkeypatch):
    run = subprocess.run
    monkeypatch.setattr(classgate.subprocess, "run", lambda a, **k: run(["sh", "-c", "echo '{}'; exit 1"], **k))
    with pytest.raises(subprocess.CalledProcessError):
        classgate.facts("x.mkv")


def test_a_broken_sound_list_admits_nothing(tmp_path):
    cg, row, _ = make(tmp_path)
    (tmp_path / "allowed.json").write_text(json.dumps({"classes": [CLS], "gate": cg.gate, "audio_class": ["x"]}))
    cg.refresh()
    assert cg.allowed["audio_class"] == {}


def test_truehd_is_admitted_by_channel_count(tmp_path, monkeypatch):
    allowed = lambda pair: {"classes": [CLS], "gate": classgate.gate_tag(), "audio_class": {CLS: [pair]}}  # noqa: E731
    for sound, ok in (("8ch", True), ("6ch", False), (None, False)):
        cg, row, _ = make(tmp_path, allowed(["truehd", "8ch"]), entry=lambda e: [*e[:3], [["truehd", sound]], *e[4:]])
        assert cg.ok(row) is ok
    cg, row, _ = make(tmp_path, allowed(["truehd", None]), entry=lambda e: [*e[:3], [["truehd", "6ch"]], *e[4:]])
    assert not cg.ok(row)  # a pair without a count opens nothing
    streams = [{"codec_type": "video", "codec_name": "hevc", "height": 1080}, {"codec_type": "audio", "codec_name": "truehd", "channels": 6}]
    monkeypatch.setattr(classgate.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps({"streams": streams}), ""))
    assert classgate.facts("a.mp4")[1] == [["truehd", "6ch"]]


def test_a_truehd_entry_without_its_channel_count_is_worked_out_again(tmp_path, monkeypatch):
    cg, row, f = make(tmp_path, entry=lambda e: [*e[:3], [["truehd", None]], *e[4:]])
    monkeypatch.setattr(classgate, "facts", lambda p: (CLS, [["truehd", "8ch"]]))
    monkeypatch.setattr(classgate, "rebuild_why", lambda p, c: None)
    assert cg.fill([row]) == 1 and cg.cache[str(f)][3] == [["truehd", "8ch"]]
    assert cg.fill([row]) == 0  # once only


def test_a_dts_sound_the_normal_probe_cannot_name_is_probed_further(monkeypatch):
    calls = []

    def run(cmd, named, **k):
        calls.append("-probesize" in cmd)
        dts = {"codec_type": "audio", "codec_name": "dts", **({"profile": named} if named and calls[-1] else {})}
        video = {"codec_type": "video", "codec_name": "hevc", "height": 1080}
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"streams": [video, dts]}), "")

    for named, want in (("DTS-HD MA", "DTS-HD MA"), (None, "?")):
        calls.clear()
        monkeypatch.setattr(classgate.subprocess, "run", lambda cmd, named=named, **k: run(cmd, named))
        assert classgate.facts("a.mp4")[1] == [["dts", want]] and calls == [False, True]


def test_a_dts_entry_without_its_profile_is_worked_out_again_once(tmp_path, monkeypatch):
    cg, row, f = make(tmp_path, entry=lambda e: [*e[:3], [["dts", None]], *e[4:]])
    monkeypatch.setattr(classgate, "facts", lambda p: (CLS, [["dts", "?"]]))
    monkeypatch.setattr(classgate, "rebuild_why", lambda p, c: None)
    assert cg.fill([row]) == 1 and cg.cache[str(f)][3] == [["dts", "?"]]
    assert cg.fill([row]) == 0 and not cg.ok(row)  # not each pass again, and a sound without a name opens nothing


def test_file_why_judges_one_file_by_the_allowed_file_of_the_running_code(tmp_path, monkeypatch):
    allowed = {"classes": [CLS], "gate": classgate.gate_tag(), "audio_class": {CLS: [["truehd", "8ch"]]}}
    (tmp_path / "a.json").write_text(json.dumps(allowed))
    monkeypatch.setattr(classgate.ClassGate.__init__, "__defaults__",
                        (classgate.ClassGate.__init__.__defaults__[0], str(tmp_path / "a.json"), str(tmp_path / "none"),
                         str(tmp_path / "none"), time.time))
    got = [(CLS, [["truehd", "8ch"], ["eac3", None]])]
    monkeypatch.setattr(classgate, "facts", lambda path: got[0])
    assert classgate.file_why("x") is None
    got[0] = (CLS, [["truehd", "6ch"]])
    assert "audio not proven" in classgate.file_why("x")
    got[0] = ("mkv-av1-10b-hdr10-none-prog-nocc-v1-uhd", [])
    assert "format not proven" in classgate.file_why("x")
    got[0] = None
    assert "format not proven" in classgate.file_why("x")
    (tmp_path / "a.json").write_text(json.dumps({**allowed, "gate": "another deploy"}))
    got[0] = (CLS, [])
    assert "format not proven" in classgate.file_why("x")


def test_a_class_tested_without_every_sound_opens_for_its_tested_sounds_only(tmp_path):
    cls = "mkv-hevc-10b-sdr-none-int-nocc-v1-hd"  # not in formats.PROVEN, which is fully open
    lim = {"classes": ["other"], "gate": classgate.gate_tag(), "sound_only": {cls: [["ac3", None]]}}
    ent = lambda c, p: lambda e: [*e[:2], cls, [[c, p]], *e[4:]]  # noqa: E731
    cg, row, _ = make(tmp_path, allowed=lim, entry=ent("ac3", None))
    assert cg.ok(row) and not cg.closed(row)
    cg, row, _ = make(tmp_path, allowed=lim, entry=ent("aac", "LC"))  # proven in other classes, not tested in this one
    assert not cg.ok(row) and cg.closed(row)
    cg, row, _ = make(tmp_path, allowed={**lim, "classes": [cls]}, entry=ent("aac", "LC"))  # fully proven since: the whole list wins
    assert cg.ok(row)
    cg, row, _ = make(tmp_path, allowed={**lim, "sound_only": {cls: "ac3"}}, entry=ent("ac3", None))  # a broken entry closes the class
    assert not cg.ok(row)


def test_a_sound_limit_never_admits_a_sound_that_is_not_proven():
    assert formats.audio_why([["ac3", None]], only=[["ac3", None]]) is None
    assert formats.audio_why([["ac3", None], ["eac3", None]], only=[["ac3", None]]) == "audio not proven: eac3/None"
    assert formats.audio_why([["truehd", "8ch"]], only=[["truehd", "8ch"], "x"]) == "audio not proven: truehd/8ch"


SOFT = "mkv-hevc-8b-sdr-none-prog-nocc-v1-uhd"  # no proven format: its live rebuild misses the picture mark


def test_a_class_open_by_twins_alone_is_still_no_proven_format(tmp_path, monkeypatch):
    cg, row, _ = make(tmp_path, entry=lambda e: [*e[:2], SOFT, *e[3:]])
    assert not cg.ok(row) and not cg.by_twins(row)
    for allowed in ({"classes": ["other"], "twins": [SOFT]}, {"classes": ["other"], "twins": "broken"}, {"classes": ["other"]},
                    {"classes": [SOFT], "twins": [SOFT]}):
        (tmp_path / "allowed.json").write_text(json.dumps({**allowed, "gate": cg.gate}))
        cg.refresh()
        by = allowed["classes"] == ["other"] and allowed.get("twins") == [SOFT]
        assert cg.by_twins(row) is by and cg.ok(row) is (by or SOFT in allowed["classes"]) and cg.closed(row) is not cg.ok(row)
        assert SOFT not in cg.allowed["classes"] or not by  # not_proven (a replacement, a backup) asks these


def test_a_class_open_by_twins_still_needs_a_rebuild_behind_it(tmp_path):
    cg, row, _ = make(tmp_path, allowed={"classes": ["other"], "twins": [SOFT], "gate": classgate.gate_tag()},
                      entry=lambda e: [*e[:2], SOFT, *e[3:5], "no GPU rebuild", 0.0])
    assert cg.by_twins(row) and not cg.ok(row) and cg.closed(row)
