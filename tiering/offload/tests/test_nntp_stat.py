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
        a.bodies, b.bodies = ({m: [b"x"] for m in x} for x in (first, second))  # what a server claims it also serves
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


def test_the_second_provider_is_asked_for_more_than_100(tmp_path, two, monkeypatch):
    monkeypatch.setattr(ns, "BODY_CAP", 1000)  # the 150 it claims are read by body here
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


def test_a_provider_that_failed_is_left_alone_for_a_while(nzb, two):
    """No new login for every file; asked again when the time is over, and trusted again once it answers."""
    c, a, b = two(IDS, IDS)
    a.refuse_auth = True
    assert c(nzb)["missing"] == 0
    n = a.connections
    assert c(nzb)["missing"] == 0 and a.connections == n
    a.refuse_auth = False
    assert c(nzb)["missing"] == 0 and a.stats == 0
    ((pool, (_, err)),) = c.down.items()
    c.down[pool] = (0.0, err)
    assert c(nzb)["missing"] == 0 and a.stats == 53 and not c.down


def test_a_provider_left_alone_is_asked_after_all_when_no_other_answers(nzb, two):
    c, a, b = two(IDS, IDS)
    a.refuse_auth = True
    assert c(nzb)["missing"] == 0 and c.down
    a.refuse_auth, b.quota = False, True
    assert c(nzb)["missing"] == 0 and a.stats == 53


def test_one_odd_reply_does_not_put_a_provider_aside(nzb, two, monkeypatch):
    c, a, b = two(IDS, IDS)
    real = ns.check_ids

    def odd(ids, pool, keep=100):
        if pool is c.pools[0]:
            raise ns.NntpUnavailable("protocol", "stat reply for another id")
        return real(ids, pool, keep)
    monkeypatch.setattr(ns, "check_ids", odd)
    assert c(nzb)["missing"] == 0 and not c.down


@pytest.mark.parametrize("how,kind", [("refuse_auth", "auth"), ("quota", "quota")])
@pytest.mark.parametrize("dead", [0, 1])
def test_a_dead_provider_is_named_behind_cannot_tell(nzb, two, dead, how, kind):
    c, *srv = two(*((IDS, IDS[:40]) if dead == 0 else (IDS[:40], IDS)))
    setattr(srv[dead], how, True)
    for _ in range(2):  # the second time from memory
        with pytest.raises(ns.NntpUnavailable) as e:
            c(nzb)
        assert (e.value.kind, e.value.cause) == ("busy", kind)
    from tiering.offload import qualify
    gone: dict = {}
    assert qualify.stat_status(nzb, [("primary", c)], gone) == "unchecked"
    assert qualify.stat_detail(nzb, [("primary", c)], gone)["primary"]["status"] == "unchecked"
    assert gone == {}  # the pool is asked on: one of its providers works


def test_the_pool_is_called_dead_only_when_every_provider_is(nzb, two):
    c, a, b = two(IDS, IDS)
    a.refuse_auth = b.refuse_auth = True
    with pytest.raises(ns.NntpUnavailable) as e:
        c(nzb)
    assert e.value.kind == "auth" and not c.down
    b.close()  # this one may be back in a minute
    with pytest.raises(ns.NntpUnavailable) as e:
        c(nzb)
    assert e.value.kind == "network" and not c.down
    a.refuse_auth = False
    assert c(nzb)["missing"] == 0  # asked again at once: nobody else had answered


def test_a_provider_that_fails_halfway_makes_nothing_missing(nzb, two, monkeypatch):
    c, a, b = two(IDS[:40], IDS)
    real = ns._Conn._line

    def line(self):
        if self.cfg.port == b.port and b.stats > 5:
            raise ns.NntpUnavailable("quota", "used up now")
        return real(self)
    monkeypatch.setattr(ns._Conn, "_line", line)
    with pytest.raises(ns.NntpUnavailable) as e:
        c(nzb)
    assert (e.value.kind, e.value.cause) == ("busy", "quota") and b.stats > 5


def test_silent_names_the_providers_that_do_not_answer(two):
    c, a, b = two(IDS, [])
    assert c.silent() == {}
    b.quota = True
    assert c.silent() == {2: "quota"}
    c, a, b = two(IDS, [])
    a.close()
    assert c.silent() == {1: "network"}


def test_a_plain_check_makes_no_body_request(nzb, two):
    """BODY is asked only where a copy is judged for full offloading (`both`): the chain trusts a STAT as it always did."""
    c, a, b = two(IDS[:40] + IDS[41:], IDS)
    b.bodies.pop(IDS[40])
    assert c(nzb)["missing"] == 0 and (a.bodies_served, b.bodies_served) == (0, 0)


def test_both_fetches_what_only_the_second_claims_and_does_not_fetch_it_again(nzb, two):
    c, a, b = two(IDS[:40] + IDS[41:], IDS)
    b.bodies.pop(IDS[40])
    assert c(nzb, both=True) == {"total": 53, "missing": 1, "missing_ids": [IDS[40]]}
    b.bodies[IDS[40]] = [b"x"]
    assert c(nzb, both=True)["missing"] == 0 and b.bodies_served == 1
    assert c(nzb, both=True)["missing"] == 0 and b.bodies_served == 1  # a yes is kept


def test_a_yes_is_kept_in_a_file_and_survives_a_restart(nzb, two, tmp_path):
    a, b = FakeNntp(IDS[:40] + IDS[41:]), FakeNntp(IDS)
    b.bodies = {m: [b"x"] for m in IDS}
    f = str(tmp_path / "body.json")
    try:
        assert ns.Checker(a.cfg(), b.cfg(), body_file=f)(nzb, both=True)["missing"] == 0 and b.bodies_served == 1
        assert ns.Checker(a.cfg(), b.cfg(), body_file=f)(nzb, both=True)["missing"] == 0 and b.bodies_served == 1
    finally:
        a.close()
        b.close()


def test_a_body_that_cannot_be_asked_is_later_never_missing(nzb, two, monkeypatch):
    c, a, b = two(IDS[:40] + IDS[41:], IDS)

    def down(self, mid):
        raise ns.NntpUnavailable("network", "reset")
    monkeypatch.setattr(ns.NntpPool, "has_body", down)
    with pytest.raises(ns.NntpUnavailable) as e:
        c(nzb, both=True)
    assert e.value.kind == "network"


def test_an_article_on_no_provider_is_missing_at_once_without_any_body(tmp_path, two):
    ids = [f"m{i}@t" for i in range(40)]
    p = tmp_path / "m.nzb"
    p.write_bytes(make_nzb(ids))
    c, a, b = two(ids[1:10], ids[10:])  # m0 is on none; 29 are on one provider only
    r = c(str(p), both=True)
    assert r["missing"] == 1 and r["missing_ids"] == ["m0@t"] and (a.bodies_served, b.bodies_served) == (0, 0)


def test_more_than_the_cap_is_read_over_some_calls_and_over_500_is_no_whole_copy(tmp_path, two, monkeypatch):
    ids = [f"m{i}@t" for i in range(60)]
    p = tmp_path / "m.nzb"
    p.write_bytes(make_nzb(ids))
    c, a, b = two([], ids)
    with pytest.raises(ns.NntpUnavailable) as e:  # 60 only the second claims: 25 read now
        c(str(p), both=True)
    assert e.value.kind == "busy" and b.bodies_served == 25
    with pytest.raises(ns.NntpUnavailable):
        c(str(p), both=True)
    assert c(str(p), both=True)["missing"] == 0 and b.bodies_served == 60
    monkeypatch.setattr(ns, "BODY_MAX", 10)
    c2, _, b2 = two([], ids)
    r = c2(str(p), both=True)
    assert r["missing"] == 60 and "only one provider claims" in r["why"] and b2.bodies_served == 0


def test_a_provider_that_does_not_answer_is_later_with_both(nzb):
    a, b = FakeNntp(IDS), FakeNntp(IDS)
    b.bodies = {m: [b"x"] for m in IDS}
    cfg_a = a.cfg()
    a.close()  # the first provider is down
    c = ns.Checker(cfg_a, b.cfg())
    try:
        with pytest.raises(ns.NntpUnavailable):
            c(nzb, both=True)
    finally:
        b.close()
        c.close()


def test_an_article_only_the_first_provider_claims_is_found_out_when_both_are_asked(nzb, two):
    """The first provider says "have it" of an article its body is not on, the second lacks it: the chain never asks the
    second, so only `both` (a file that keeps little on disk) sees it."""
    c, a, b = two(IDS, IDS[:40] + IDS[41:])
    a.bodies.pop(IDS[40])
    assert c(nzb)["missing"] == 0
    assert c(nzb, both=True) == {"total": 53, "missing": 1, "missing_ids": [IDS[40]]}
    assert b.stats == 53  # the chain never asked the second; that mode asked it for every article


def test_a_provider_that_failed_is_not_asked_again_for_every_file_when_both_are_asked(nzb, two):
    c, a, b = two(IDS, IDS)
    a.refuse_auth = True
    with pytest.raises(ns.NntpUnavailable):
        c(nzb, both=True)
    n = a.connections
    with pytest.raises(ns.NntpUnavailable):
        c(nzb, both=True)
    assert a.connections == n and c.down  # left alone for a while, as the chain does


def test_two_threads_saving_their_yes_at_once_leave_a_whole_file_and_old_entries_go(tmp_path):
    import json
    import os
    import threading
    import time
    f = str(tmp_path / "b.json")
    srv = FakeNntp([])
    c = ns.Checker(srv.cfg(), body_file=f)
    c.body_yes = {f"old{i}": time.time() - ns.BODY_KEEP_S - 5 for i in range(3)}

    def add(k):
        for i in range(300):
            with c._body_mu:
                c._body_known()[f"{k}{i}"] = time.time()
            c._body_keep()
    ts = [threading.Thread(target=add, args=(k,)) for k in "abcd"]
    [t.start() for t in ts]
    [t.join() for t in ts]
    data = json.load(open(f))
    assert len(data) == 1200 and not any(k.startswith("old") for k in data) and os.listdir(tmp_path) == ["b.json"]
    srv.close()
