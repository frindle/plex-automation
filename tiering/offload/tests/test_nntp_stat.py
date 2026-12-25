import gzip

import pytest

from fakes_intake import FakeNntp, make_nzb, self_signed_cert
from tiering.offload import nntp_stat as ns

IDS = [f"seg{i}@t" for i in range(53)]


@pytest.fixture
def nzb(tmp_path):
    p = tmp_path / "a.nzb"
    p.write_bytes(make_nzb(IDS))
    return str(p)


def test_all_present(nzb):
    s = FakeNntp(IDS)
    try:
        r = ns.check_nzb(nzb, s.cfg())
    finally:
        s.close()
    assert r == {"total": 53, "missing": 0, "missing_ids": []}
    assert s.stats == 53
    assert 1 <= s.connections <= 3  # pooled


def test_missing_ids_reported(nzb):
    s = FakeNntp(IDS[:10] + IDS[12:])
    try:
        r = ns.check_nzb(nzb, s.cfg())
    finally:
        s.close()
    assert r["missing"] == 2 and r["missing_ids"] == IDS[10:12]


def test_missing_ids_capped_at_100(tmp_path):
    ids = [f"m{i}@t" for i in range(250)]
    p = tmp_path / "b.nzb.gz"
    p.write_bytes(gzip.compress(make_nzb(ids)))
    s = FakeNntp([])
    try:
        r = ns.check_nzb(str(p), s.cfg())
    finally:
        s.close()
    assert r["total"] == 250 and r["missing"] == 250 and len(r["missing_ids"]) == 100


def test_tls_with_self_signed_cert(tmp_path, nzb):
    cert = self_signed_cert(tmp_path)
    if cert is None:
        pytest.skip("no openssl")
    s = FakeNntp(IDS, cert=cert)
    try:
        r = ns.check_nzb(nzb, s.cfg(tls=True, cafile=cert[0], host="localhost"))
        assert r["missing"] == 0
        ns.reset()  # the budget keeps idle links per provider, not per cafile
        with pytest.raises(ns.NntpUnavailable) as e:  # cert not trusted without cafile
            ns.check_nzb(nzb, s.cfg(tls=True, host="localhost"))
        assert e.value.kind == "network"
    finally:
        s.close()


def test_bad_login_is_auth_not_missing(nzb):
    s = FakeNntp(IDS)
    s.refuse_auth = True
    try:
        with pytest.raises(ns.NntpUnavailable) as e:
            ns.check_nzb(nzb, s.cfg())
    finally:
        s.close()
    assert e.value.kind == "auth"


def test_quota_is_quota_not_missing(nzb):
    s = FakeNntp(IDS)
    s.quota = True
    try:
        with pytest.raises(ns.NntpUnavailable) as e:
            ns.check_nzb(nzb, s.cfg())
    finally:
        s.close()
    assert e.value.kind == "quota"


def test_refused_greeting_is_auth(nzb):
    s = FakeNntp(IDS)
    s.greeting_code = "502"
    try:
        with pytest.raises(ns.NntpUnavailable) as e:
            ns.check_nzb(nzb, s.cfg())
    finally:
        s.close()
    assert e.value.kind == "auth"


def test_server_down_is_network(nzb):
    s = FakeNntp(IDS)
    cfg = s.cfg()
    s.close()
    with pytest.raises(ns.NntpUnavailable) as e:
        ns.check_nzb(nzb, cfg)
    assert e.value.kind == "network"


def test_checker_reuses_connections(nzb):
    s = FakeNntp(IDS)
    try:
        c = ns.Checker(s.cfg(conns=2))
        c(nzb)
        n = s.connections
        c(nzb)
        assert s.connections == n
        c.close()
    finally:
        s.close()


def test_odd_ids_count_as_missing_without_breaking_the_stream(tmp_path):
    p = tmp_path / "c.nzb"
    p.write_bytes(make_nzb(["ok@t", "bad id@t", "ok2@t"]))
    s = FakeNntp(["ok@t", "ok2@t"])
    try:
        r = ns.check_nzb(str(p), s.cfg())
    finally:
        s.close()
    assert r["total"] == 3 and r["missing_ids"] == ["bad id@t"]


def test_from_env_and_repr_hides_secrets():
    env = {"NNTP_PRIMARY_HOST": "h.example", "NNTP_PRIMARY_PORT": "119", "NNTP_PRIMARY_USER": "me",
           "NNTP_PRIMARY_PASS": "hunter2", "NNTP_PRIMARY_CONNS": "4"}
    c = ns.ProviderCfg.from_env("primary", env)
    assert (c.port, c.conns, c.tls) == (119, 4, True)
    assert "hunter2" not in repr(c) and "h.example" not in repr(c)
    assert ns.ProviderCfg.from_env("secondary", env) is None


def _seg(ids):
    return "".join(f'<segment bytes="100" number="{i + 1}">{m}</segment>' for i, m in enumerate(ids))


def _file(subject, ids):
    subject = subject.replace("&", "&amp;").replace('"', "&quot;")  # as NZB writers escape it
    return (f'<file subject="{subject}"><groups><group>a.b</group></groups>'
            f"<segments>{_seg(ids)}</segments></file>")


def _two_file_nzb(media_ids, side_ids, side_subject, side_first=False):
    media = _file(f'[1/2] - "Some.Movie.2019.1080p.mkv" yEnc (1/{len(media_ids)})', media_ids)
    side = _file(side_subject, side_ids)
    body = side + media if side_first else media + side
    return (f'<?xml version="1.0" encoding="UTF-8"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">'
            f"{body}</nzb>").encode()


@pytest.mark.parametrize("subject", ['[2/2] - "Some.Movie.2019.1080p.H.264-GRP.nfo" yEnc (1/1)',
                                     '[2/2] - "Some.Movie.2019.1080p.SFV" yEnc (1/1)',
                                     '[2/2] - "proof.jpg" yEnc (1/1)',
                                     '"Some.Movie.2019.1080p" [2/2] - "some.movie.nfo" yEnc (1/1)'])
@pytest.mark.parametrize("side_first", [False, True])
def test_side_file_articles_are_not_asked(tmp_path, subject, side_first):
    media = [f"v{i}@t" for i in range(20)]
    p = tmp_path / "s.nzb"
    p.write_bytes(_two_file_nzb(media, ["side1@t"], subject, side_first=side_first))
    assert list(ns.iter_nzb_ids(str(p))) == media
    s = FakeNntp(media)  # the side file's article is gone, the media's are all there
    try:
        r = ns.check_nzb(str(p), s.cfg())
    finally:
        s.close()
    assert r == {"total": 20, "missing": 0, "missing_ids": []}


@pytest.mark.parametrize("subject", ['[2/2] - "Some.Movie.2019.1080p.part02.rar" yEnc (1/1)',
                                     '[2/2] - "Some.Movie.2019.1080p.vol00+01.par2" yEnc (1/1)',
                                     '[2/2] - "Some.Movie.2019.1080p.H.264-GRP.mkv" yEnc (1/1)',
                                     "[2/2] - a1b2c3d4e5f6.nfo yEnc (1/1)",  # no quoted name: counted
                                     '"Some.Movie.2019-GRP.nzb" [01/45] - "some.movie.part01.rar" yEnc (1/1)',
                                     "a1b2c3d4e5f6a1b2c3d4e5f6 (1/1)"])
def test_release_and_unnamed_files_are_asked(tmp_path, subject):
    media = [f"v{i}@t" for i in range(20)]
    p = tmp_path / "s.nzb"
    p.write_bytes(_two_file_nzb(media, ["side1@t"], subject))
    assert list(ns.iter_nzb_ids(str(p))) == media + ["side1@t"]
    s = FakeNntp(media)
    try:
        r = ns.check_nzb(str(p), s.cfg())
    finally:
        s.close()
    assert r["missing"] == 1 and r["missing_ids"] == ["side1@t"]


def test_nzb_of_side_files_only_has_nothing_to_ask(tmp_path):
    p = tmp_path / "n.nzb"
    p.write_bytes(_two_file_nzb([], ["n1@t", "n2@t"], '"x.nfo" yEnc (1/2)'))
    assert list(ns.iter_nzb_ids(str(p))) == []


def test_side_files_skipped_in_gzipped_nzb(tmp_path):
    media = [f"v{i}@t" for i in range(5)]
    p = tmp_path / "g.nzb.gz"
    p.write_bytes(gzip.compress(_two_file_nzb(media, ["n1@t"], '[2/2] - "x.NFO" yEnc (1/1)', side_first=True)))
    assert list(ns.iter_nzb_ids(str(p))) == media


@pytest.fixture
def two():
    """``two(ids, ids)`` -> (a Checker over two providers holding those ids, the two servers)."""
    made = []

    def make(first, second):
        a, b = FakeNntp(first), FakeNntp(second)
        c = ns.Checker(a.cfg(), b.cfg())
        made.extend((c, a, b))
        return c, a, b
    yield make
    for x in made:
        x.close()


def test_two_providers_count_as_one(nzb, two):
    """Neither one has the whole file, together they do; the second is asked only for the rest."""
    c, a, b = two(IDS[:40], IDS[30:])
    assert c(nzb) == {"total": 53, "missing": 0, "missing_ids": []}
    assert (a.stats, b.stats) == (53, 13)
    assert c.check_ids(IDS[38:42])["missing"] == 0


def test_an_article_is_missing_only_when_both_lack_it(nzb, two):
    c, _, _ = two(IDS[:40], IDS[42:])
    assert c(nzb) == {"total": 53, "missing": 2, "missing_ids": IDS[40:42]}


def test_the_second_provider_is_asked_for_more_than_100(tmp_path, two):
    ids = [f"m{i}@t" for i in range(300)]
    p = tmp_path / "m.nzb"
    p.write_bytes(make_nzb(ids))
    c, _, _ = two([], ids[150:])
    r = c(str(p))
    assert r["missing"] == 150 and r["missing_ids"] == ids[:100]


def test_a_provider_that_does_not_answer_never_makes_an_article_missing(nzb, two):
    c, a, b = two(IDS[:40], IDS)
    b.close()
    with pytest.raises(ns.NntpUnavailable) as e:
        c(nzb)
    assert e.value.kind == "busy"  # "cannot tell" to every caller, not a dead provider
    assert c.check_ids(IDS[:40])["missing"] == 0  # the first one has these: the second is not needed


def test_the_second_provider_answers_alone_when_the_first_is_down(nzb, two):
    c, a, b = two(IDS, IDS)
    a.close()
    assert c(nzb)["missing"] == 0


def test_no_provider_answers(nzb, two):
    c, a, b = two(IDS, IDS)
    a.close()
    b.close()
    with pytest.raises(ns.NntpUnavailable) as e:
        c(nzb)
    assert e.value.kind == "network"
