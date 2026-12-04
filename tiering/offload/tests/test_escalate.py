import json

from tiering.offload import escalate
from tiering.offload import newznab as nz

# Synthetic titles, keys and hosts throughout.

FEED = b"""<?xml version="1.0"?>
<rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">
<channel><title>Indexer One</title><newznab:response offset="0" total="2"/>
<item><title>Secret.Movie.2020.2160p-GRP</title><guid isPermaLink="true">https://indexer.example.test/details/abc123</guid>
<link>https://indexer.example.test/getnzb/abc123.nzb?apikey=SECRETKEY123</link>
<newznab:attr name="size" value="123456789"/><newznab:attr name="x-private" value="p"/><odd private="1">v</odd></item>
<item><title>Other.Movie.2021.1080p-GRP</title><guid>def456</guid><link>https://indexer.example.test/getnzb/def456.nzb</link></item>
<item><title>Third</title></item>
</channel></rss>"""


def test_shape_keeps_structure_and_no_values():
    shape = escalate.shape_of(FEED)
    for leak in ("Secret", "Movie", "GRP", "abc123", "SECRETKEY", "apikey", "indexer.example", "Indexer One",
                 "123456789", "x-private", "odd", "private", "newznab.com", "Third"):
        assert leak not in shape, leak
    assert not any(ch.isdigit() for ch in shape)
    lines = shape.splitlines()
    assert lines[0] == "rss @version"
    assert "  channel" in lines
    assert "      guid @isPermaLink text" in lines
    assert "      attr @name=size @value" in lines
    assert "      attr @name @value" in lines  # an attr name outside the format is not passed on
    assert "      x @x text" in lines
    assert sum(1 for line in lines if line == "    item") == 2  # the third item only repeats the first two


def test_shape_of_something_that_is_not_xml():
    assert escalate.shape_of(b"<!DOCTYPE html><html><body>Sign in, Sam<br></body></html>") == "not xml: html page\n"
    # a page that happens to be well-formed is read as XML: names outside the format are all "x"
    assert escalate.shape_of(b"<html><body>Sign in, Sam</body></html>") == "x\n  x text\n"
    assert escalate.shape_of(b'{"error": "key SECRET"}') == "not xml: json\n"
    assert escalate.shape_of(b"<rss><channel>") == "not xml: broken xml\n"
    assert escalate.shape_of(b"   ") == "not xml: empty\n"
    assert escalate.shape_of(b"Too many requests for 192.0.2.7") == "not xml: other\n"


class _Res:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def reporter(sent, status=202, fail=False, state=None, mode="on", component="newznab"):
    def opener(req, timeout=None):
        if fail:
            raise OSError("down")
        sent.append((req.full_url, dict(req.header_items()), json.loads(req.data)))
        return _Res(status)
    return escalate.Reporter("owner/repo", component, "http://queue.example.test:8080/", "t" * 32,
                             opener=opener, today=lambda: "2026-11-30", mode=mode, state_path=state,
                             sleep=lambda s: None)


def test_reporter_posts_at_counts_3_10_and_dedupes_by_shape():
    sent = []
    r = reporter(sent)
    got = [r.note("schema", "feed-items-unreadable", FEED) for _ in range(10)]
    assert got == [False, False, True, False, False, False, False, False, False, True]
    assert [b["count"] for _, _, b in sent] == [3, 10]
    url, headers, body = sent[0]
    assert url == "http://queue.example.test:8080/api/escalations"
    assert headers["Authorization"] == "Bearer " + "t" * 32
    assert (body["repo"], body["component"], body["error_class"], body["signal"]) == (
        "owner/repo", "newznab", "code-fixable", "feed-items-unreadable")
    assert body["fields"]["kind"] == "schema"
    assert body["first_day"] == body["last_day"] == "2026-11-30"
    assert len(body["fingerprint"]) == 64 and body["fingerprint"] == sent[1][2]["fingerprint"]
    assert body["fingerprint"] == escalate.fingerprint("newznab", "feed-items-unreadable", escalate.sanitize(escalate.shape_of(FEED)))
    assert body["fields"]["answer"] == "rss @version"
    assert body["fixture"]["name"] == "feed-items-unreadable-%s.txt" % body["fingerprint"][:8]
    assert body["fixture"]["text"] == escalate.sanitize(escalate.shape_of(FEED))
    assert body["pointer"] == {"files": ["tiering/offload/newznab.py"], "fn": "NewznabClient._parse",
                               "test": "tiering/offload/tests/test_escalate.py"}
    # a different answer is a different report
    other = [r.note("schema", "feed-not-xml", b"<html>") for _ in range(3)]
    assert other == [False, False, True]
    assert sent[-1][2]["fingerprint"] != body["fingerprint"] and sent[-1][2]["count"] == 3


def test_reporter_never_raises_and_says_when_nothing_was_accepted():
    assert reporter([], fail=True).note("schema", "feed-not-xml", b"x") is False
    assert reporter([], status=422).note("schema", "feed-not-xml", b"x") is False
    full = reporter([])
    for i in range(escalate.MAX_KINDS):
        full.note("schema", "s%d" % i, b"x")
    assert full.note("schema", "one-too-many", b"x") is False


def test_from_env_is_off_unless_all_three_are_set_and_dry_until_enabled():
    env = {"ESCALATION_QUEUE_URL": "http://queue.example.test:8080", "ESCALATION_QUEUE_TOKEN": "t" * 32,
           "ESCALATION_REPO": "owner/repo"}
    r = escalate.from_env("newznab", env)
    assert isinstance(r, escalate.Reporter) and r.mode == "dry"
    assert escalate.from_env("newznab", dict(env, ESCALATION_MODE="on")).mode == "on"
    assert escalate.from_env("newznab", dict(env, ESCALATION_MODE="off")) is None
    for missing in env:
        assert escalate.from_env("newznab", {k: v for k, v in env.items() if k != missing}) is None
    assert escalate.from_env("newznab", dict(env, ESCALATION_QUEUE_URL="file:///etc/passwd")) is None
    assert escalate.from_env("newznab", {}) is None
    assert escalate.from_env("not-registered", env) is None


def _client(seen):
    return nz.NewznabClient([nz.Indexer("one", "https://indexer.example.test", "k")],
                            on_unreadable=lambda signal, raw: seen.append((signal, raw)))


def test_client_reports_a_feed_it_cannot_read():
    seen = []
    c = _client(seen)
    ix = c.indexers[0]
    assert len(c._parse(ix, FEED)) == 3
    assert seen == []
    try:
        c._parse(ix, b"<html>busy")
        raise AssertionError("expected NewznabError")
    except nz.NewznabError:
        pass
    assert seen == [("feed-not-xml", b"<html>busy")]
    moved = b"<rss><channel><item><name>A</name></item><item><name>B</name></item></channel></rss>"
    assert c._parse(ix, moved) == []
    assert seen[-1] == ("feed-items-unreadable", moved)
    assert c._parse(ix, b"<rss><channel></channel></rss>") == [] and len(seen) == 2  # an empty feed is not a fault


def test_a_failing_reporter_does_not_fail_the_search():
    def boom(signal, raw):
        raise RuntimeError("reporter broke")
    c = nz.NewznabClient([nz.Indexer("one", "https://indexer.example.test", "k")], on_unreadable=boom)
    assert c._parse(c.indexers[0], b"<rss><channel><item><name>A</name></item></channel></rss>") == []
