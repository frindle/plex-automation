"""An exact release AltMount cannot import, and the listings our own checks strike.

Seen live: an exact release went to AltMount, whose history slot came back Failed with
"failed to iterate RAR archive ...: rardecode: bad volume number", while our own STAT found
every article. AltMount-only evidence is not proof the release is bad: nothing is struck
that night. The runner keeps the upload's content key and records one doubt for it when the
night is over, unless the night was an AltMount incident (failures on several rows); a doubt
on a second night strikes the upload and the next listing gets its turn. Our own evidence
(1% or more of the articles missing on the primary after a recheck, a password, the wrong
size) strikes at once, before AltMount sees the NZB."""
import logging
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
SEG_CHECK_MSG = ("fast-fail segment check failed: no regular files were successfully processed "
                 "(all files failed validation)")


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


def client(w, tmp_path, wall):
    """An indexer client on the state file run_keeping_strikes uses (the runner's view)."""
    return nz.NewznabClient([nz.Indexer("one", w.nz.url, "nzkey")],
                            state_path=str(tmp_path / "nz-state.json"),
                            min_interval=0, grab_interval=0, wall=wall)


def listing(guid):
    return nz.Release(title=REL, guid=guid, size=0, indexer="one", resolution=0)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, alt_title=None)
    yield w
    w.close()


# ---------------------------------------------------------------- AltMount's message, one word

def test_classifier_words():
    c = am.classify_fail
    assert c(RAR_MSG) == "rar_unreadable"
    assert c("archive is password protected") == "passworded"
    assert c("missing segments in the set") == "missing_articles"
    assert c("no media files found") == "no_media"
    assert c(SEG_CHECK_MSG) == "missing_articles"
    assert c("First segment has no data") == "missing_articles"
    assert c("something unheard of") == "other"
    assert c("") == "other"
    for own in ("provider connection refused", "dial tcp: i/o timeout", "context deadline exceeded",
                "dial tcp 10.0.0.9:563: connect: connection refused",
                "read tcp 10.0.0.2:41234->10.0.0.9:563: read: connection reset by peer",
                "nntp conn: EOF", "no usable providers"):
        assert c(own) is None, own


def test_an_archive_eof_is_the_archive_not_altmount_trouble():
    """Review repro: "unexpected EOF" inside an archive error is the archive's, not a dropped
    connection. EOF is transport only together with a connection."""
    assert am.classify_fail("failed to iterate RAR archive: unexpected EOF") == "rar_unreadable"
    assert am.classify_fail("unexpected EOF") == "other"
    assert am.classify_fail("connection closed: EOF") is None


def test_an_unquoted_inner_file_name_steers_nothing():
    """Review repro: a file name in the message, unquoted, with a trouble word in it."""
    c = am.classify_fail
    assert c("failed to iterate RAR archive The.Lost.Connection.2019.1080p.BluRay.x264-GRP"
             ".part01.rar: rardecode: bad volume number") == "rar_unreadable"
    assert c("Connection.Refused.2019.1080p-GRP.part03.rar: crc mismatch") == "other"
    assert c("Timeout.2020.1080p-GRP.r00: checksum error") == "other"
    assert c("EOF.2020.1080p-GRP: Failed") == "other"


@pytest.mark.parametrize("name", ["Connection.Lost.2020.1080p-GRP", "Timeout.2020.1080p-GRP",
                                  "Password.Cracker.2020.1080p-GRP", "EOF.2020.1080p-GRP"])
def test_release_name_words_do_not_make_the_failure_altmounts_own(name):
    msg = f'failed to iterate RAR archive "{name}": rardecode: bad volume number'
    assert am.classify_fail(msg, (name,)) == "rar_unreadable"
    assert am.classify_fail(f"{name}: no media files found", (name,)) == "no_media"
    assert am.classify_fail(f"Failed: {name}", (name,)) == "other"


def test_the_nzbs_own_file_names_are_taken_out(world):
    """A name with spaces is not caught by its shape; import_nzb passes the NZB's own file
    names, so "Connection Refused" in one is not read as AltMount's transport trouble."""
    inner = "Connection Refused 2019.part01.rar"
    nzb = make_nzb(IDS, name=f"&quot;{inner}&quot;", seg_bytes=100)
    assert am.nzb_file_names(nzb)[0] == inner
    assert am.classify_fail(f"{inner}: crc mismatch") is None  # what the shape alone gives
    world.am.fail, world.am.fail_message = True, f"{inner}: crc mismatch"
    imp = am.ImportClient(world.am.url, APIKEY, poll_interval=0, sleep=lambda s: None)
    with pytest.raises(am.ImportFailed) as ei:
        imp.import_nzb(nzb, "n")
    assert ei.value.reason == "other"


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


# ---------------------------------------------------------------- AltMount-only evidence

@pytest.mark.parametrize("msg,word", [
    (RAR_MSG, "rar_unreadable"),
    ("failed to iterate RAR archive: unexpected EOF", "rar_unreadable"),
    ("archive is password protected", "passworded"),
    ("no media files found", "no_media"),
    (SEG_CHECK_MSG, "missing_articles"),
    ("something unheard of", "other")])
def test_clean_stat_and_an_altmount_failure_strike_nothing(world, tmp_path, msg, word):
    """Review repro (blocker 1): our STAT finds every article, AltMount fails the import. A
    good upload must not be struck by its content key: the next night it is tried again,
    and imports once AltMount works."""
    another_upload(world, "exact2", "two")
    world.am.fail, world.am.fail_message = True, msg
    wall = Wall()
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert r.reasons == ["altmount_suspect"]
    imp = r.steps["import"]
    assert imp["altmount_suspect"] is True and imp["stat_clean"] is True
    assert imp["import_fail"] == word and imp["upload"] == q.content_key(world.nzb)
    assert "struck" not in imp and "struck_why" not in r.steps["nzb"]
    assert world.nz.gets == ["exact"] and len(world.am.uploads) == 1  # one import, no other
    ix = client(world, tmp_path, wall)
    assert not ix.is_bad(listing("exact"))
    assert not ix.is_bad(q._content_rel(q.content_key(world.nzb)))
    wall.t += DAY
    world.am.fail = False  # AltMount works again
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert world.nz.gets.count("exact") == 1  # the same good upload again, from the kept NZB
    assert r.steps["import"]["ok"] is True
    # the same upload went to AltMount both nights (the other one only as a restore path)
    assert [u[1] for u in world.am.uploads[:2]] == [world.nzb, world.nzb]


def test_two_nights_of_doubt_strike_the_upload_and_the_next_listing_gets_its_turn(world, tmp_path):
    another_upload(world, "exact2", "two")
    world.am.fail_by_nzb = {world.nzb: RAR_MSG}  # only the first listing's upload fails
    wall = Wall()
    key = q.content_key(world.nzb)
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert r.reasons == ["altmount_suspect"] and r.steps["import"]["upload"] == key
    assert q.doubt_uploads(client(world, tmp_path, wall), [key]) == 0  # night 1 over: a doubt
    wall.t += DAY
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert r.reasons == ["altmount_suspect"] and world.nz.gets == ["exact"]
    assert len(world.am.uploads) == 2  # tried both nights, downloaded once
    assert q.doubt_uploads(client(world, tmp_path, wall), [key]) == 1  # night 2 over: struck
    wall.t += DAY
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert world.nz.gets[:2] == ["exact", "exact2"]
    assert r.steps["nzb"]["struck_why"] == ["altmount_suspect"]
    assert r.steps["import"]["ok"] is True and len(world.am.uploads) == 3
    ix = client(world, tmp_path, wall)
    assert ix.is_bad(listing("exact")) and ix.bad_why(listing("exact")) == "altmount_suspect"


def test_one_failed_import_is_sent_once(world, tmp_path):
    """Live: a failed NZB reached AltMount twice a minute apart. One qualify sends one NZB,
    whatever else is listed (copies of the same upload, other uploads)."""
    for g in ("dup1", "dup2"):
        world.nz.releases[g] = {"title": REL, "nzb": world.nzb}
    another_upload(world, "exact2", "two")
    world.am.fail, world.am.fail_message = True, SEG_CHECK_MSG
    r = run_keeping_strikes(world, tmp_path)
    assert r.reasons == ["altmount_suspect"]
    assert len(world.am.uploads) == 1 and world.nz.gets == ["exact"]


def test_provider_trouble_is_import_unsure_and_not_struck(world, tmp_path):
    another_upload(world, "exact2", "two")
    world.am.fail, world.am.fail_message = True, "provider connection refused: i/o timeout"
    r = run_keeping_strikes(world, tmp_path)
    assert r.reasons == ["import_unsure"]
    assert "struck" not in r.steps["import"] and len(world.am.uploads) == 1
    run_keeping_strikes(world, tmp_path)
    assert len(world.am.uploads) == 2  # not struck: the same listing again
    assert world.nz.gets == ["exact"]  # downloaded once


def test_archive_error_is_nzb_error(world, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(q, "archive_nzb", boom)
    r = run_keeping_strikes(world, tmp_path)
    assert r.reasons == ["nzb_error"] and r.steps["nzb"]["error"] == "OSError"
    assert world.am.uploads == []


# ---------------------------------------------------------------- grabs

def test_struck_listings_cost_no_grab(world, tmp_path):
    """Review repro (blocker 2): four struck exact listings, then a good fifth. The struck
    ones are passed over without a grab, so the fifth is fetched and imported."""
    for i in range(4):
        another_upload(world, f"x{i}", f"x{i}_")
    articles_gone(world, "s", "x0_", "x1_", "x2_")  # exact, x0, x1, x2: gone from Usenet
    wall = Wall()
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert world.nz.gets == ["exact", "x0", "x1", "x2"]  # MAX_GRABS fetched, all struck
    # x3 is left: not a miss (searched again only in a week, when the strikes have expired)
    assert r.reasons == ["nzb_unsure"] and r.steps["nzb"]["why"] == "grab_cap"
    assert world.am.uploads == []
    assert r.steps["nzb"]["missing_segments_primary"] == q.MAX_GRABS
    wall.t += DAY
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert world.nz.gets[4] == "x3"  # the four struck ones cost no grab
    assert r.steps["import"]["ok"] is True and len(world.am.uploads) == 1
    assert r.steps["nzb"]["struck_why"] == ["missing_segments_primary"]


@pytest.mark.parametrize("partial", [False, True])
def test_runner_waits_a_week_when_every_listing_was_read_and_is_bad(tmp_path, monkeypatch, partial):
    """31 such rows a day were searched again the next night for the same answer. With a listing
    that could not be read (``partial``) the row is still tried the next night."""
    res = q.QualifyResult(False, ["nzb_bad"], {}, {"nzb": {"ok": False, "why": "zero_size", "partial": partial}})
    rig, id, calls = _rig(tmp_path, monkeypatch, res)
    replaced = []
    try:
        rig.runner._replace_on = lambda: True
        rig.runner._spawn = lambda fn: fn()
        rig.runner._replace_one = lambda id, why: replaced.append(why)
        rig.runner._demote_one(rig.db, id, rig.clock())
        assert calls == [id] and (str(id) in rig.runner.nzb_miss) is (not partial)
        assert replaced == []  # no other release is looked for because of it, as before
    finally:
        rig.close()


def test_runner_tries_a_capped_row_the_next_night_not_in_a_week(tmp_path, monkeypatch):
    res = q.QualifyResult(False, ["nzb_unsure"], {}, {"nzb": {"ok": False, "why": "grab_cap"}})
    rig, id, calls = _rig(tmp_path, monkeypatch, res)
    try:
        now = rig.clock()
        rig.runner._demote_one(rig.db, id, now)
        assert calls == [id]
        assert str(id) not in rig.runner.nzb_miss  # not a miss: tried the next night
        assert "indexers_hold" not in rig.runner.night  # the row's own: other rows go on
        assert id in rig.runner._tonight(now)["tried"]  # not again tonight
        assert id not in rig.runner.unsure_retry
    finally:
        rig.close()


def test_grabs_per_qualify_are_capped(world, tmp_path):
    for i in range(8):
        another_upload(world, f"x{i}", f"x{i}_")
    articles_gone(world, "s", *[f"x{i}_" for i in range(8)])
    run_keeping_strikes(world, tmp_path)
    assert len(world.nz.gets) == q.MAX_GRABS and world.am.uploads == []


def test_size_is_checked_before_any_stat(world, tmp_path):
    world.nz.releases["exact"]["nzb"] = make_nzb(["tiny@t"], seg_bytes=10)
    world.prim.ids = list(world.prim.ids) + ["tiny@t"]
    before = world.prim.stats
    r = run_keeping_strikes(world, tmp_path)
    assert not r.ok and world.prim.stats == before and world.am.uploads == []


# ---------------------------------------------------------------- strikes keep their reason

def test_cross_post_of_a_struck_upload_is_struck_as_long(world, tmp_path):
    """The same upload on another listing is struck for as long as the upload (a passworded
    set: LOOSE_REFUTED_TTL_S), not BAD_TTL_S, so it is not grabbed again every week."""
    encrypted_world(world, rar5(encrypted_file=True))
    world.nz.releases["dup"] = {"title": REL, "nzb": world.nz.releases["exact"]["nzb"]}
    wall = Wall()
    r = run_keeping_strikes(world, tmp_path, wall=wall)
    assert world.nz.gets == ["exact", "dup"] and world.am.uploads == []
    assert r.steps["nzb"]["struck_why"] == ["passworded"]
    ix = client(world, tmp_path, wall)
    assert ix.bad_ttl(listing("dup")) == q.LOOSE_REFUTED_TTL_S
    assert ix.bad_why(listing("dup")) == "passworded"
    wall.t += nz.BAD_TTL_S + DAY
    run_keeping_strikes(world, tmp_path, wall=wall)
    assert world.nz.gets == ["exact", "dup"]  # neither grabbed again a week later


def test_runner_log_names_what_was_struck(tmp_path, monkeypatch, caplog):
    res = q.QualifyResult(False, ["no_exact_nzb"], {}, {"nzb": {
        "ok": False, "struck_why": ["missing_segments_primary", "passworded"]}})
    rig, id, calls = _rig(tmp_path, monkeypatch, res)
    try:
        with caplog.at_level(logging.INFO, logger="tiering.runner"):
            rig.runner._demote_one(rig.db, id, rig.clock())
    finally:
        rig.close()
    assert ("qualify failed: no_exact_nzb (struck: missing_segments_primary, passworded)"
            in caplog.text)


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
    """Live: 1549 of 1549 segments missing on our primary, and still sent to AltMount. Our
    STAT runs first: such an upload is struck and never sent."""
    articles_gone(world, "s")  # the release is gone from Usenet
    r = run_keeping_strikes(world, tmp_path)
    assert world.am.uploads == []  # AltMount was never called
    assert r.reasons == ["no_exact_nzb"]
    assert r.steps["nzb"]["rejected"] == [{"why": "missing_segments_primary"}]
    assert r.steps["nzb"]["struck_why"] == ["missing_segments_primary"]
    run_keeping_strikes(world, tmp_path)
    assert world.nz.gets.count("exact") == 1  # struck: not grabbed again


def test_a_stored_nzb_gone_from_the_primary_is_never_sent(world, tmp_path):
    path = nz.archive_nzb(world.nzb, str(tmp_path / "old"), REL)
    articles_gone(world, "s")
    r = run_keeping_strikes(world, tmp_path, row={**world.row, "nzb_path": path})
    # struck by content, so the listing of the same upload is passed over; nothing else is listed
    assert r.reasons == ["no_exact_nzb"] and world.am.uploads == []
    assert r.steps["nzb"]["struck_why"] == ["missing_segments_primary"]


def test_a_stored_nzb_gone_from_the_primary_gives_way_to_another_upload(world, tmp_path):
    """A row kept the NZB of an earlier offload and that upload lost its articles since: it answered
    missing_segments_primary every night and never looked for the other upload of the release."""
    path = nz.archive_nzb(world.nzb, str(tmp_path / "old"), REL)
    another_upload(world, "exact2", "two")
    articles_gone(world, "s")
    r = run_keeping_strikes(world, tmp_path, row={**world.row, "nzb_path": path})
    assert len(world.am.uploads) == 1 and r.steps["import"]["ok"] is True
    assert r.steps["nzb"]["reused"] is False and r.fields["nzb_path"] != path


def test_a_stored_nzb_gone_and_only_dead_listings_ends_as_a_miss(world, tmp_path):
    """The stored NZB took the row's failed nights back to 0 before the search, so with no NZB behind
    any listing the row stayed nzb_unsure every night and never became no_exact_nzb."""
    path = nz.archive_nzb(world.nzb, str(tmp_path / "old"), REL)
    articles_gone(world, "s")
    world.nz.releases["exact"]["nzb"] = b"<html><body>gone</body></html>"
    wall, nights = Wall(), []
    for _ in range(4):  # the first night's page may be maintenance: it does not count
        r = run_keeping_strikes(world, tmp_path, wall=wall, row={**world.row, "nzb_path": path})
        nights.append((r.reasons[0], r.steps["nzb"].get("why")))
        wall.t += DAY
    assert nights[0][0] == "nzb_unsure" and nights[-1] == ("no_exact_nzb", "grab_failed"), nights


def test_missing_first_candidate_goes_to_the_next_without_importing_it(world, tmp_path):
    another_upload(world, "exact2", "two")
    articles_gone(world, "s")
    r = run_keeping_strikes(world, tmp_path)
    assert world.nz.gets[:2] == ["exact", "exact2"]
    assert len(world.am.uploads) == 1 and r.steps["import"]["ok"] is True
    assert r.steps["nzb"]["missing_segments_primary"] == 1


def test_a_bad_nzb_gives_way_to_the_next_listing_the_same_night(world, tmp_path):
    """The qualify ended at a listing whose NZB has no byte counts: the good one beside it waited a night."""
    world.nz.releases["exact"]["nzb"] = make_nzb(IDS, seg_bytes=0)
    another_upload(world, "exact2", "two")
    r = run_keeping_strikes(world, tmp_path)
    assert world.nz.gets[:2] == ["exact", "exact2"]
    assert len(world.am.uploads) == 1 and r.steps["import"]["ok"] is True
    assert r.steps["nzb"]["nzb_bad"] == 1


def test_a_bad_nzb_with_no_listing_after_it_is_still_nzb_bad(world, tmp_path):
    world.nz.releases["exact"]["nzb"] = make_nzb(IDS, seg_bytes=0)
    r = run_keeping_strikes(world, tmp_path)
    assert r.reasons == ["nzb_bad"] and r.steps["nzb"]["why"] == "zero_size" and world.am.uploads == []
    assert r.steps["nzb"]["struck_why"] == ["nzb_bad"]  # the runner's log line names the strike


def test_a_bad_nzb_is_partial_only_when_another_listing_was_not_read(world, tmp_path, monkeypatch):
    world.nz.releases["exact"]["nzb"] = make_nzb(IDS, seg_bytes=0)
    assert run_keeping_strikes(world, tmp_path / "a").steps["nzb"]["partial"] is False
    another_upload(world, "exact2", "two")
    real = nz.NewznabClient.fetch_nzb

    def fetch(self, rel):
        if "exact2" in rel.guid:
            raise nz.ItemFailed("HTTP 404")
        return real(self, rel)
    monkeypatch.setattr(nz.NewznabClient, "fetch_nzb", fetch)
    r = run_keeping_strikes(world, tmp_path / "b")
    assert r.reasons == ["nzb_bad"] and r.steps["nzb"]["partial"] is True


def test_under_one_percent_missing_imports_and_step_4_refuses_it(world, tmp_path):
    """Under the strike line our STAT does not stop the import; step 4 still refuses an
    upload with any article missing on the primary (missing_segments_primary)."""
    ids = [f"big{i}@t" for i in range(200)]
    nzb = make_nzb(ids, seg_bytes=len(world.content) * 21 // 20 // 200 + 1)
    world.nz.releases["exact"]["nzb"] = nzb
    world.prim.ids = list(world.prim.ids) + ids[1:]  # one of 200: 0.5%
    world.sec.ids = list(world.sec.ids) + ids
    r = run_keeping_strikes(world, tmp_path)
    assert len(world.am.uploads) == 1, r.steps
    assert r.reasons == ["missing_segments_primary"]
    assert r.steps["stat_primary"]["missing"] == 1
    assert "struck_why" not in r.steps["nzb"]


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


def _suspect_rows(rig, id, keys):
    """Each row's qualify fails with altmount_suspect on its own upload key."""
    ids = _three_rows(rig, id)
    by_id = dict(zip(ids, keys))
    calls = []

    def qual(row):
        calls.append(row["id"])
        return q.QualifyResult(False, ["altmount_suspect"], {}, {"import": {
            "ok": False, "altmount_suspect": True, "upload": by_id[row["id"]]}})
    rig.deps.qualify = qual
    return ids, calls


def test_an_altmount_incident_night_doubts_no_upload(tmp_path, monkeypatch):
    """Blocker 4: AltMount failing three rows in one night is AltMount's trouble. The alert
    goes out, and no row's upload is doubted for that night."""
    rig, id, _ = _rig(tmp_path, monkeypatch, None)
    doubted = []
    rig.deps.doubt = lambda keys: doubted.append(list(keys)) or 0
    try:
        ids, calls = _suspect_rows(rig, id, ["k1", "k2", "k3"])
        now = rig.clock()
        for rid in ids:
            rig.runner._demote_one(rig.db, rid, now)
        assert calls == ids
        assert [a["kind"] for a in _alerts(rig)].count("altmount_suspect") == 1
        rig.runner._tonight(now + DAY)  # the night is over
        assert doubted == []
    finally:
        rig.close()


def test_an_identical_upload_altmount_refuses_is_doubted_like_our_own(tmp_path, monkeypatch):
    res = q.QualifyResult(False, ["copies_unsure"], {}, {"copies": {"ok": False, "why": "altmount_suspect", "upload": "k1"}})
    rig, id, calls = _rig(tmp_path, monkeypatch, res)
    doubted = []
    rig.deps.doubt = lambda keys: doubted.append(list(keys)) or 0
    try:
        now = rig.clock()
        rig.runner._demote_one(rig.db, id, now)
        rig.deps.weekly = lambda db, summary=None: summary.update(suspect={"other": "k2"})  # one the top-up met
        rig.runner._weekly_worker()
        rig.runner._tonight(now + DAY)
        assert doubted == [["k1", "k2"]]
    finally:
        rig.close()


def test_a_quiet_night_doubts_its_uploads_when_it_is_over(tmp_path, monkeypatch):
    rig, id, _ = _rig(tmp_path, monkeypatch, None)
    doubted = []
    rig.deps.doubt = lambda keys: doubted.append(list(keys)) or 0
    try:
        ids, calls = _suspect_rows(rig, id, ["k1", "k2", "k3"])
        now = rig.clock()
        for rid in ids[:2]:
            rig.runner._demote_one(rig.db, rid, now)
        assert doubted == [] and _alerts(rig) == []  # nothing during the night
        # a restart keeps the night's doubts
        rig.runner = runner.Runner(rig.cfg, rig.deps, clock=rig.clock, sleep=lambda s: None)
        rig.runner._tonight(now + DAY)
        assert doubted == [["k1", "k2"]]
        rig.runner._tonight(now + DAY + 60)  # once
        assert doubted == [["k1", "k2"]]
    finally:
        rig.close()
