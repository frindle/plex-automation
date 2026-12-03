"""An exact release AltMount cannot import is struck and the next exact listing is tried.

Seen live: the row's exact release went to AltMount, whose history slot came back Failed with
"failed to iterate RAR archive ...: rardecode: bad volume number". The reason was thrown
away, nothing was struck, and every night the same release was grabbed and imported again."""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from fakes_intake import make_nzb  # noqa: E402
from test_usenet_read import yenc  # noqa: E402
from test_import_unsure import _rig  # noqa: E402
from test_loose_candidates import Wall, run_keeping_strikes  # noqa: E402
from test_qualify import APIKEY, IDS, REL, World  # noqa: E402
from tiering.offload import altmount as am  # noqa: E402
from tiering.offload import newznab as nz  # noqa: E402
from tiering.offload import qualify as q  # noqa: E402
from tiering.offload import rar_peek  # noqa: E402
from tiering.offload import runner  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from test_import_unsure import _alerts  # noqa: E402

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


def articles_gone(w, *prefixes):
    """Our own providers no longer hold the articles of the uploads with these id prefixes
    (the World's own upload is "s")."""
    for n in (w.prim, w.sec):
        n.ids = [i for i in n.ids if not i.startswith(prefixes)]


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
    world.am.fail_by_nzb = {world.nzb: "no media files found"}  # the first listing's upload
    r = run_keeping_strikes(world, tmp_path)
    assert world.nz.gets[:2] == ["exact", "exact2"]  # (later grabs are restore alternatives)
    assert r.steps["import"] == {"ok": True, "import_tries": 2, "import_fails": ["no_media"]}
    assert r.steps["hash"]["ok"] is True  # qualify went on past the import
    assert len(world.am.uploads) == 2


def test_all_candidates_fail_import_is_no_importable_nzb(world, tmp_path):
    another_upload(world, "exact2", "two")
    world.am.fail, world.am.fail_message = True, "no media files found"
    r = run_keeping_strikes(world, tmp_path)
    assert r.reasons == ["no_importable_nzb"]
    imp = r.steps["import"]
    assert imp["import_fail"] == "no_media" and imp["import_tries"] == 2
    assert "rardecode" not in repr(r.steps) and "Some.Made.Up" not in repr(r.steps)
    assert world.nz.gets == ["exact", "exact2"]


def test_tries_are_bounded(world, tmp_path):
    for i in range(5):
        another_upload(world, f"x{i}", f"x{i}_")
    world.am.fail, world.am.fail_message = True, "archive is password protected"
    r = run_keeping_strikes(world, tmp_path)
    assert r.reasons == ["no_importable_nzb"]
    assert len(world.am.uploads) == q.MAX_IMPORT_TRIES == r.steps["import"]["import_tries"]


@pytest.mark.parametrize("msg", [
    "fast-fail segment check failed: no regular files were successfully processed "
    "(all files failed validation)",
    "First segment has no data",
    "something unheard of"])
def test_altmount_failure_with_articles_present_is_suspect_then_struck(world, tmp_path, msg):
    """Our own providers hold every article: AltMount's fetch may be what failed. The first
    night nothing is struck; the same listing failing a night later is."""
    another_upload(world, "exact2", "two")
    world.am.fail, world.am.fail_message = True, msg
    wall = Wall()
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert r.reasons == ["altmount_suspect"]
    imp = r.steps["import"]
    assert imp["altmount_suspect"] is True and imp["import_fail"] in ("missing_articles", "other")
    assert "struck" not in imp and len(world.am.uploads) == 1
    wall.t += DAY  # the second suspect night: now it counts against that upload
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert world.nz.gets[:3] == ["exact", "exact", "exact2"]
    assert r.reasons == ["altmount_suspect"]  # the next listing is on its first suspect night
    wall.t += DAY
    run_keeping_strikes(world, tmp_path, wall=wall)
    assert "exact" not in world.nz.gets[3:]  # struck: not grabbed again


def test_release_fault_is_struck_even_when_our_stat_is_ok(world, tmp_path):
    another_upload(world, "exact2", "two")
    world.am.fail, world.am.fail_message = True, "archive is password protected"
    wall = Wall()
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert r.reasons == ["no_importable_nzb"] and len(world.am.uploads) == 2
    wall.t += nz.BAD_TTL_S + DAY  # a release fault is struck for the long TTL
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert world.nz.gets == ["exact", "exact2"] and len(world.am.uploads) == 2


def test_same_upload_on_another_indexer_is_struck_once(world, tmp_path):
    """Three listings of one upload: one import, one strike, no second import of the bytes."""
    for g in ("dup1", "dup2"):
        world.nz.releases[g] = {"title": REL, "nzb": world.nzb}
    world.am.fail, world.am.fail_message = True, "no media files found"
    r = run_keeping_strikes(world, tmp_path)
    assert len(world.am.uploads) == 1
    assert r.reasons == ["no_importable_nzb"]


def test_struck_pending_listing_is_no_grab_and_no_unsure(world, tmp_path):
    another_upload(world, "exact2", "two")
    world.am.fail_by_nzb = {world.nzb: "no media files found"}
    wall = Wall()
    run_keeping_strikes(world, tmp_path, wall=wall)
    gets = len(world.nz.gets)
    wall.t += DAY
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert "exact" not in world.nz.gets[gets:]  # struck: passed over without a grab
    assert r.reasons != ["import_unsure"]


def test_archive_error_in_the_retry_loop_is_nzb_error(world, tmp_path, monkeypatch):
    another_upload(world, "exact2", "two")
    world.am.fail_by_nzb = {world.nzb: "no media files found"}
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise OSError("disk full")

    monkeypatch.setattr(q, "archive_nzb", boom)
    r = run_keeping_strikes(world, tmp_path)
    assert r.reasons == ["nzb_error"], r.reasons
    assert r.steps["nzb"]["error"] == "OSError" or r.steps["import"].get("error") == "OSError"


def test_size_is_checked_before_any_stat(world, tmp_path):
    world.nz.releases["exact"]["nzb"] = make_nzb(["tiny@t"], seg_bytes=10)
    world.prim.ids = list(world.prim.ids) + ["tiny@t"]
    before = world.prim.stats
    r = run_keeping_strikes(world, tmp_path)
    assert not r.ok and world.prim.stats == before and world.am.uploads == []


def test_single_missing_article_under_one_percent_is_not_struck(world, tmp_path):
    ids = [f"big{i}@t" for i in range(200)]
    nzb = make_nzb(ids, seg_bytes=len(world.content) * 21 // 20 // 200 + 1)
    world.nz.releases["exact"]["nzb"] = nzb
    world.prim.ids = list(world.prim.ids) + ids[1:]  # one of 200: 0.5%
    world.sec.ids = list(world.sec.ids) + ids
    r = run_keeping_strikes(world, tmp_path)
    assert len(world.am.uploads) == 1, r.steps


def test_grabs_per_qualify_are_capped(world, tmp_path):
    for i in range(8):
        another_upload(world, f"x{i}", f"x{i}_")
    world.am.fail, world.am.fail_message = True, "no media files found"
    run_keeping_strikes(world, tmp_path)
    assert len(world.nz.gets) <= q.MAX_IMPORT_TRIES + 1


@pytest.mark.parametrize("name", ["Connection.Lost.2020.1080p-GRP", "Timeout.2020.1080p-GRP",
                                  "Password.Cracker.2020.1080p-GRP", "EOF.2020.1080p-GRP"])
def test_release_name_words_do_not_make_the_failure_altmounts_own(name):
    msg = f'failed to iterate RAR archive "{name}": rardecode: bad volume number'
    assert am.classify_fail(msg, (name,)) == "rar_unreadable"
    assert am.classify_fail(f"{name}: no media files found", (name,)) == "no_media"
    assert am.classify_fail(f"Failed: {name}", (name,)) == "other"


def test_segment_wording_is_missing_articles():
    c = am.classify_fail
    assert c("fast-fail segment check failed: no regular files were successfully processed "
             "(all files failed validation)") == "missing_articles"
    assert c("First segment has no data") == "missing_articles"


def test_passworded_import_failure_is_struck_whatever_our_providers_say(world, tmp_path):
    another_upload(world, "exact2", "two")
    world.am.fail_by_nzb = {world.nzb: "archive is password protected"}
    r = run_keeping_strikes(world, tmp_path)  # every article is present on our providers
    assert world.nz.gets[:2] == ["exact", "exact2"]
    assert r.steps["import"]["import_fails"] == ["passworded"]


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
    assert "exact" not in world.nz.gets and world.nz.gets[0] == "exact2"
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


# ---------------------------------------------------------------- the RAR peek

def vint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def r4(typ, flags, size=13):
    return (b"\0\0" + bytes([typ]) + flags.to_bytes(2, "little") + size.to_bytes(2, "little")
            ).ljust(size, b"\0")


def rar4(file_flags=0, main_flags=0):
    return rar_peek.RAR4 + r4(0x73, main_flags) + r4(0x74, file_flags, 40) + b"\0" * 64


def r5(typ, flags=0, rest=b"", extra=b""):
    body = vint(typ) + vint(flags | (1 if extra else 0)) + (vint(len(extra)) if extra else b"") + rest
    return b"\0\0\0\0" + vint(len(body) + len(extra)) + body + extra


FILE5 = vint(0) + vint(0) + vint(0) + vint(0) + vint(0) + vint(1) + b"a"  # file flags .. name


def rar5(encrypted_file=False, encrypted_headers=False):
    out = rar_peek.RAR5 + r5(1, 0, vint(0))
    if encrypted_headers:
        return out + r5(4, 0, vint(0) + b"\0" * 20) + b"\0" * 64
    rec = bytes([2, 1, 0]) if encrypted_file else bytes([2, 5, 0])
    return out + r5(2, 0, FILE5, extra=rec) + b"\0" * 64


@pytest.mark.parametrize("head,want", [
    (rar4(), "clear"), (rar4(file_flags=0x0004), "encrypted"), (rar4(main_flags=0x0080), "encrypted"),
    (rar5(), "clear"), (rar5(encrypted_file=True), "encrypted"),
    (rar5(encrypted_headers=True), "encrypted"), (b"not a rar", "unknown"), (rar_peek.RAR5, "unknown")])
def test_rar_header_classifier(head, want):
    assert rar_peek.classify(head) == want


def test_first_volume_is_the_lowest_part():
    def nzb(*names):
        files = "".join(f'<file subject="x &quot;{n}&quot; yEnc"><segments>'
                        f'<segment bytes="1" number="1">{n}@t</segment></segments></file>' for n in names)
        return f'<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">{files}</nzb>'.encode()
    assert rar_peek.first_volume(nzb("a.part02.rar", "a.part01.rar", "a.nfo")) == "a.part01.rar@t"
    assert rar_peek.first_volume(nzb("a.r00", "a.rar")) == "a.rar@t"
    assert rar_peek.first_volume(nzb("a.mkv")) is None


def encrypted_world(world, head):
    """The first exact listing is a RAR set whose first volume has this header."""
    name = "&quot;a.part01.rar&quot;"
    nzb = make_nzb(IDS, name=name, seg_bytes=len(world.content) * 21 // 20 // len(IDS) + 1)
    world.nz.releases["exact"]["nzb"] = nzb
    world.prim.bodies[IDS[0]] = yenc(head, 1, 1, 1, len(head))
    return nzb


def test_encrypted_rar_is_struck_and_never_sent_to_altmount(world, tmp_path):
    encrypted_world(world, rar5(encrypted_file=True))
    another_upload(world, "exact2", "two")
    r = run_keeping_strikes(world, tmp_path)
    assert world.nz.gets[:2] == ["exact", "exact2"]
    assert len(world.am.uploads) == 1  # only the second went to AltMount
    assert r.steps["nzb"]["passworded"] == 1
    assert r.steps["nzb"]["rejected"] == [{"why": "passworded"}]
    run_keeping_strikes(world, tmp_path)  # struck: not grabbed again
    assert world.nz.gets.count("exact") == 1


def test_only_encrypted_candidate_is_no_exact_nzb(world, tmp_path):
    encrypted_world(world, rar4(file_flags=0x0004))
    r = run_keeping_strikes(world, tmp_path)
    assert world.am.uploads == [] and r.reasons == ["no_exact_nzb"]
    assert r.steps["nzb"]["rejected"] == [{"why": "passworded"}]


def test_clear_rar_is_imported_and_peek_recorded(world, tmp_path):
    encrypted_world(world, rar4())
    r = run_keeping_strikes(world, tmp_path)
    assert r.steps["nzb"]["peek"] == "clear" and len(world.am.uploads) == 1


def test_peek_fails_open_when_the_article_cannot_be_fetched(world, tmp_path):
    encrypted_world(world, rar4(file_flags=0x0004))
    world.prim.bodies.clear()  # the provider answers 430 for the article
    r = run_keeping_strikes(world, tmp_path)
    assert r.steps["nzb"]["peek"] == "unknown" and len(world.am.uploads) == 1


def test_peek_fails_open_on_a_connection_error():
    class Boom:
        def __init__(self, cfg):
            pass

        def open(self):
            raise OSError("down")

        def close(self):
            pass
    nzb = make_nzb(["a@t"], name="&quot;a.rar&quot;")
    from tiering.offload.nntp_stat import ProviderCfg
    assert rar_peek.peek(nzb, ProviderCfg("127.0.0.1", tls=False), conn_factory=Boom) == "unknown"
    assert rar_peek.peek(nzb, None) == "unknown"


# ---------------------------------------------------------------- our own STAT before the import

def test_all_missing_nzb_is_struck_before_any_import_call(world, tmp_path):
    articles_gone(world, "s")  # the release is gone from Usenet
    r = run_keeping_strikes(world, tmp_path)
    assert world.am.uploads == []  # AltMount was never called
    assert r.reasons == ["no_exact_nzb"]
    assert r.steps["nzb"]["rejected"] == [{"why": "missing_articles"}]
    run_keeping_strikes(world, tmp_path)
    assert world.nz.gets.count("exact") == 1  # struck: not grabbed again


def test_missing_first_candidate_goes_to_the_next_without_importing_it(world, tmp_path):
    another_upload(world, "exact2", "two")
    articles_gone(world, "s")
    r = run_keeping_strikes(world, tmp_path)
    assert world.nz.gets[:2] == ["exact", "exact2"]
    assert len(world.am.uploads) == 1 and r.steps["import"]["ok"] is True
    assert r.steps["nzb"]["missing_articles"] == 1


def _three_rows(rig, id):
    lib = rig.runner.disk[id]
    for c in ("e", "f"):
        path = lib + "." + c
        with open(path, "wb") as fh:
            fh.write(b"x" * 64)
        row = dict(st.get(rig.db, id), id=c * 16, lib_path=path)
        st.upsert(rig.db, row)
        rig.runner.disk[row["id"]] = path
    return [id, "e" * 16, "f" * 16]


def test_runner_altmount_suspect_is_not_rerun_and_alerts_at_three_rows(tmp_path, monkeypatch):
    res = q.QualifyResult(False, ["altmount_suspect"], {},
                          {"import": {"ok": False, "altmount_suspect": True}})
    rig, id, calls = _rig(tmp_path, monkeypatch, res)
    try:
        ids = _three_rows(rig, id)
        now = rig.clock()
        for i, rid in enumerate(ids):
            rig.runner._demote_one(rig.db, rid, now)
            assert calls.count(rid) == 1, "not tried again the same night"
            kinds = [a["kind"] for a in _alerts(rig)]
            assert "altmount_unreachable" not in kinds
            assert kinds.count("altmount_suspect") == (1 if i == 2 else 0)
        rig.runner._demote_one(rig.db, ids[0], now)
        assert [a["kind"] for a in _alerts(rig)].count("altmount_suspect") == 1
    finally:
        rig.close()
