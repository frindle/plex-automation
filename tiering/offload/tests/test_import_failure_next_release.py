"""An exact release AltMount cannot import is struck and the next exact listing is tried.

Seen live: the row's exact release went to AltMount, whose history slot came back Failed with
"failed to iterate RAR archive ...: rardecode: bad volume number". The reason was thrown
away, nothing was struck, and every night the same release was grabbed and imported again."""
import os
import pathlib
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from fakes_intake import make_nzb  # noqa: E402
from test_import_unsure import _rig  # noqa: E402
from test_loose_candidates import run_keeping_strikes  # noqa: E402
from test_qualify import APIKEY, IDS, REL, World  # noqa: E402
from tiering.offload import altmount as am  # noqa: E402
from tiering.offload import qualify as q  # noqa: E402
from tiering.offload import runner  # noqa: E402

DAY = 86400.0
RAR_MSG = ('failed to iterate RAR archive "Some.Made.Up.Release.1080p-GRP": '
           'rardecode: bad volume number')


def another_upload(w, guid, prefix):
    """Another exact listing (same name) of another upload: other message-ids, all present."""
    ids = [f"{prefix}{i}@t" for i in range(len(IDS))]
    nzb = make_nzb(ids, seg_bytes=len(w.content) * 21 // 20 // len(IDS) + 1)
    w.nz.releases[guid] = {"title": REL, "nzb": nzb}
    w.prim.ids = list(w.prim.ids) + ids
    w.sec.ids = list(w.sec.ids) + ids
    return nzb


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, alt_title=None)
    yield w
    w.close()


def test_classifier_words():
    c = am.classify_fail
    assert c(RAR_MSG) == "rar_unreadable"
    assert c("archive is password protected") == "passworded"
    assert c("missing segments in the set") == "missing_articles"
    assert c("no media files found") == "no_media"
    assert c("something unheard of") == "other"
    assert c("") == "other"
    for own in ("provider connection refused", "dial tcp: i/o timeout", "context deadline exceeded"):
        assert c(own) is None


def test_failed_slot_carries_the_word_not_the_message(world):
    world.am.fail, world.am.fail_message = True, RAR_MSG
    imp = am.ImportClient(world.am.url, APIKEY, poll_interval=0, sleep=lambda s: None)
    with pytest.raises(am.ImportFailed) as ei:
        imp.import_nzb(world.nzb, "n")
    assert ei.value.reason == "rar_unreadable"
    assert "rardecode" not in str(ei.value) and "Some.Made.Up" not in str(ei.value)


def test_provider_message_is_altmount_error_not_import_failed(world):
    world.am.fail, world.am.fail_message = True, "provider connection refused: i/o timeout"
    imp = am.ImportClient(world.am.url, APIKEY, poll_interval=0, sleep=lambda s: None)
    with pytest.raises(am.AltMountError) as ei:
        imp.import_nzb(world.nzb, "n")
    assert not isinstance(ei.value, am.ImportFailed)


def test_first_exact_fails_import_second_imports(world, tmp_path):
    another_upload(world, "exact2", "two")
    world.am.fail_by_nzb = {world.nzb: RAR_MSG}  # the first listing's upload
    r = run_keeping_strikes(world, tmp_path)
    assert world.nz.gets == ["exact", "exact2"]
    assert r.steps["import"] == {"ok": True, "import_tries": 2, "import_fails": ["rar_unreadable"]}
    assert r.steps["hash"]["ok"] is True  # qualify went on past the import
    assert len(world.am.uploads) == 2


def test_all_candidates_fail_import_is_no_importable_nzb(world, tmp_path):
    another_upload(world, "exact2", "two")
    world.am.fail, world.am.fail_message = True, RAR_MSG
    r = run_keeping_strikes(world, tmp_path)
    assert r.reasons == ["no_importable_nzb"]
    imp = r.steps["import"]
    assert imp["import_fail"] == "rar_unreadable" and imp["import_tries"] == 2
    assert "rardecode" not in repr(r.steps) and "Some.Made.Up" not in repr(r.steps)
    assert world.nz.gets == ["exact", "exact2"]


def test_tries_are_bounded(world, tmp_path):
    for i in range(5):
        another_upload(world, f"x{i}", f"x{i}_")
    world.am.fail, world.am.fail_message = True, RAR_MSG
    r = run_keeping_strikes(world, tmp_path)
    assert r.reasons == ["no_importable_nzb"]
    assert len(world.am.uploads) == q.MAX_IMPORT_TRIES == r.steps["import"]["import_tries"]


def test_provider_trouble_is_import_unsure_and_not_struck(world, tmp_path):
    another_upload(world, "exact2", "two")
    world.am.fail, world.am.fail_message = True, "provider connection refused: i/o timeout"
    r = run_keeping_strikes(world, tmp_path)
    assert r.reasons == ["import_unsure"]
    assert "struck" not in r.steps["import"] and len(world.am.uploads) == 1
    run_keeping_strikes(world, tmp_path)
    assert world.nz.gets == ["exact", "exact"]  # not struck: the same listing again


def test_passworded_listing_is_skipped_before_any_grab(world, tmp_path):
    world.nz.releases["exact"]["attrs"] = {"password": 1}
    another_upload(world, "exact2", "two")
    r = run_keeping_strikes(world, tmp_path)
    assert world.nz.gets == ["exact2"]
    assert r.steps["nzb"]["passworded"] == 1
    assert r.steps["nzb"]["rejected"] == [{"why": "passworded"}]


def test_only_passworded_listing_is_never_grabbed(world, tmp_path):
    world.nz.releases["exact"]["attrs"] = {"password": 2}
    r = run_keeping_strikes(world, tmp_path)
    assert world.nz.gets == [] and world.am.uploads == []
    assert r.steps["nzb"]["rejected"] == [{"why": "passworded"}]


def test_runner_retries_no_importable_nzb_weekly(tmp_path, monkeypatch):
    res = q.QualifyResult(False, ["no_importable_nzb"], {},
                          {"import": {"ok": False, "import_fail": "rar_unreadable"}})
    rig, id, calls = _rig(tmp_path, monkeypatch, res)
    try:
        now = rig.clock()
        rig.runner._demote_one(rig.db, id, now)
        assert calls == [id]
        rig.runner._demote_one(rig.db, id, now + DAY)
        assert calls == [id], "not searched again the next night"
        rig.runner._demote_one(rig.db, id, now + (runner.NZB_MISS_DAYS + 1) * DAY)
        assert calls == [id, id]
    finally:
        rig.close()
