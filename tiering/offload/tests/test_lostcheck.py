"""lostcheck.confirm: one failed promote is never proof the exact copy is gone."""
import json

from fakes_intake import FakeState
from tiering.offload import lostcheck


OK = {"primary": "ok", "secondary": "ok"}


class Reader:
    def __init__(self, missing=(), size=100):
        self.missing, self._size = set(missing), size

    def size(self, path):
        if path in self.missing:
            raise RuntimeError("webdav status 404")
        return self._size


class Importer:
    def __init__(self, new="/remote/new.mkv"):
        self.new, self.calls = new, []

    def import_nzb(self, raw, name):
        self.calls.append(raw)
        return self.new


def row(tmp_path, **kw):
    nzb = tmp_path / "e.nzb"
    nzb.write_bytes(b"<nzb/>")
    base = {"id": "a", "state": "failed", "nzb_path": str(nzb), "remote_path": "/remote/old.mkv",
            "size": 100, "head_len": 10}
    base.update(kw)
    return base


def run(tmp_path, st, r, reader, importer=None, stat_nzb=lambda p: OK, recheck=None, manifests=None):
    return lostcheck.confirm(None, r, state=st, reader=reader, importer=importer or Importer(),
                             manifest_dir=manifests, stat_nzb=stat_nzb, recheck=recheck,
                             read_nzb=lambda p: open(p, "rb").read())


def test_altmount_404_is_reimported_from_the_stored_nzb_not_lost(tmp_path):
    r = row(tmp_path)
    st = FakeState([r])
    (tmp_path / "a.json").write_text(json.dumps({"id": "a", "remote_path": "/remote/old.mkv"}))
    imp = Importer()
    verdict = run(tmp_path, st, r, Reader(missing={"/remote/old.mkv"}), imp, manifests=str(tmp_path),
                  recheck=lambda *a: "right")
    assert verdict == "readable" and imp.calls == [b"<nzb/>"]
    assert st.rows["a"]["remote_path"] == "/remote/new.mkv"
    assert "remote_reimported" in [e[1] for e in st.events]
    assert json.load(open(tmp_path / "a.json"))["remote_path"] == "/remote/new.mkv"


def test_a_manifest_left_on_the_import_that_is_gone_follows_the_row(tmp_path):
    """The row was pointed at the new import, then the manifest write failed or the runner was killed.
    tierfs reads the manifest's path, so every remote read of the row would fail."""
    r = row(tmp_path, remote_path="/remote/new.mkv")
    (tmp_path / "a.json").write_text(json.dumps({"id": "a", "remote_path": "/remote/old.mkv"}))
    imp = Importer()
    run(tmp_path, FakeState([r]), r, Reader(missing={"/remote/old.mkv"}), imp, manifests=str(tmp_path))
    assert imp.calls == [], "the row's import answers: nothing is imported again"
    assert json.load(open(tmp_path / "a.json"))["remote_path"] == "/remote/new.mkv"


def test_a_manifest_whose_own_import_still_answers_is_left_alone(tmp_path):
    r = row(tmp_path, remote_path="/remote/new.mkv")
    (tmp_path / "a.json").write_text(json.dumps({"id": "a", "remote_path": "/remote/old.mkv"}))
    run(tmp_path, FakeState([r]), r, Reader(), manifests=str(tmp_path))
    assert json.load(open(tmp_path / "a.json"))["remote_path"] == "/remote/old.mkv"
    run(tmp_path, FakeState([r]), r, Reader(), manifests=str(tmp_path / "none"))  # no manifest: no error


def test_a_reimported_remote_with_an_article_gone_everywhere_is_gone_not_readable(tmp_path):
    r = row(tmp_path)
    gone = {"primary": "missing", "secondary": "missing"}
    v = run(tmp_path, FakeState([r]), r, Reader(missing={"/remote/old.mkv"}), Importer(),
            stat_nzb=lambda p: gone, recheck=lambda *a: "right")
    assert v == "gone"


def test_reimport_with_another_size_is_unsure(tmp_path):
    r = row(tmp_path)
    st = FakeState([r])
    verdict = run(tmp_path, st, r, Reader(missing={"/remote/old.mkv"}, size=99))
    assert verdict == "unsure"


class FailingImporter(Importer):
    def import_nzb(self, raw, name):
        raise RuntimeError("altmount cannot import it")


def test_a_404_that_cannot_be_reimported_is_gone_when_the_articles_are_gone_everywhere(tmp_path):
    """Takedown: AltMount's import is gone and importing again fails because no provider has the articles."""
    r = row(tmp_path)
    gone = {"primary": "missing", "secondary": "missing"}
    v = run(tmp_path, FakeState([r]), r, Reader(missing={"/remote/old.mkv"}), FailingImporter(),
            stat_nzb=lambda p: gone, recheck=lambda *a: "right")
    assert v == "gone"


def test_a_404_that_cannot_be_reimported_with_the_articles_present_is_unsure(tmp_path):
    r = row(tmp_path)
    v = run(tmp_path, FakeState([r]), r, Reader(missing={"/remote/old.mkv"}), FailingImporter(),
            recheck=lambda *a: "right")
    assert v == "unsure"


def test_missing_articles_on_every_provider_is_gone(tmp_path):
    r = row(tmp_path)
    assert run(tmp_path, FakeState([r]), r, Reader(), stat_nzb=lambda p: {"primary": "missing", "secondary": "missing"}) == "gone"


def test_a_provider_that_cannot_be_asked_is_unsure_never_gone(tmp_path):
    r = row(tmp_path)
    assert run(tmp_path, FakeState([r]), r, Reader(), stat_nzb=lambda p: {"primary": "unchecked", "secondary": "missing"}) == "unsure"


def test_transient_miss_then_present_reads_as_readable(tmp_path):
    r = row(tmp_path)
    verdicts = iter([{"a": "missing", "b": "missing"}, OK])
    st = FakeState([r])
    first = run(tmp_path, st, r, Reader(), stat_nzb=lambda p: next(verdicts), recheck=lambda *a: True)
    second = run(tmp_path, st, r, Reader(), stat_nzb=lambda p: next(verdicts), recheck=lambda *a: True)
    assert (first, second) == ("gone", "readable"), "only a verdict that holds twice, later, can delete"


def test_articles_present_but_the_chunk_still_reads_wrong_is_gone(tmp_path):
    r = row(tmp_path)
    assert run(tmp_path, FakeState([r]), r, Reader(), recheck=lambda d, rw, off: False) == "gone"


def test_confirm_never_raises(tmp_path):
    r = row(tmp_path)

    def boom(*a):
        raise OSError("x")
    assert run(tmp_path, FakeState([r]), r, Reader(), recheck=boom) == "unsure"


def _real_stat(per_provider):
    """The runner's per-provider wiring over qualify.stat_detail, with fake checkers
    (label -> the ids that provider lacks)."""
    from tiering.offload import qualify

    def chk(ids):
        return lambda p: {"total": 5, "missing": len(ids), "missing_ids": list(ids)}
    return lambda path: qualify.stat_detail(path, [(label, chk(ids)) for label, ids in per_provider.items()])


def _real_ids(per_provider):
    """stat_ids over fake checkers that lack the given ids (what check_ids answers)."""
    from tiering.offload import qualify

    def chk(lack):
        def check_ids(ids):
            miss = [i for i in ids if i in lack]
            return {"total": len(ids), "missing": len(miss), "missing_ids": miss}
        return type("C", (), {"check_ids": staticmethod(check_ids)})()
    return lambda ids: qualify.stat_ids(ids, [(label, chk(lack)) for label, lack in per_provider.items()])


def test_a_copy_one_provider_has_whole_is_not_gone_with_the_real_stat_status(tmp_path):
    """The secondary lacks an article, the primary has them all: the copy reads (from the primary)."""
    r = row(tmp_path)
    stat = _real_stat({"secondary": ["x"], "primary": []})
    assert run(tmp_path, FakeState([r]), r, Reader(), stat_nzb=stat,
               recheck=lambda d, rw, off: "right") == "readable"
    assert run(tmp_path, FakeState([r]), r, Reader(), stat_nzb=stat,
               recheck=lambda d, rw, off: "unknown") == "unsure"


def test_the_same_article_missing_on_every_provider_is_gone(tmp_path):
    r = row(tmp_path)
    lack = {"secondary": ["x"], "primary": ["x", "y"]}
    assert lostcheck.confirm(None, r, state=FakeState([r]), reader=Reader(), importer=Importer(),
                             manifest_dir=None, stat_nzb=_real_stat(lack), stat_ids=_real_ids(lack),
                             recheck=lambda *a: "right", read_nzb=lambda p: b"") == "gone"


def test_each_provider_missing_a_different_article_is_not_gone(tmp_path):
    """The primary lacks B, the secondary lacks A: AltMount reads each article from the other one.
    The verdict comes from a read of the chunk, not from the two lists."""
    r = row(tmp_path)
    lack = {"secondary": ["a"], "primary": ["b"]}
    reads = []

    def recheck(d, rw, off):
        reads.append(off)
        return "right"

    def go():
        return lostcheck.confirm(None, r, state=FakeState([r]), reader=Reader(), importer=Importer(),
                                 manifest_dir=None, stat_nzb=_real_stat(lack), stat_ids=_real_ids(lack),
                                 recheck=recheck, read_nzb=lambda p: b"")
    assert go() == "readable" and len(reads) == 1
    reads.clear()
    r2 = dict(r)
    recheck_wrong = lambda d, rw, off: "wrong"  # noqa: E731
    assert lostcheck.confirm(None, r2, state=FakeState([r2]), reader=Reader(), importer=Importer(),
                             manifest_dir=None, stat_nzb=_real_stat(lack), stat_ids=_real_ids(lack),
                             recheck=recheck_wrong, read_nzb=lambda p: b"") == "gone"


def test_an_article_that_turns_up_on_the_second_stat_is_not_gone(tmp_path):
    r = row(tmp_path)
    first = {"secondary": ["x"], "primary": ["x"]}
    again = {"secondary": [], "primary": ["x"]}  # the secondary has it now
    assert lostcheck.confirm(None, r, state=FakeState([r]), reader=Reader(), importer=Importer(),
                             manifest_dir=None, stat_nzb=_real_stat(first), stat_ids=_real_ids(again),
                             recheck=lambda *a: "right", read_nzb=lambda p: b"") == "readable"


def test_ids_that_cannot_be_asked_again_are_unsure(tmp_path):
    r = row(tmp_path)
    lack = {"secondary": ["x"], "primary": ["x"]}

    def boom(ids):
        raise OSError("x")
    assert lostcheck.confirm(None, r, state=FakeState([r]), reader=Reader(), importer=Importer(),
                             manifest_dir=None, stat_nzb=_real_stat(lack), stat_ids=boom,
                             recheck=lambda *a: "right", read_nzb=lambda p: b"") == "unsure"


def test_a_live_twin_means_the_copy_is_not_confirmed_gone(tmp_path):
    twin = tmp_path / "twin.nzb"
    twin.write_bytes(b"<nzb/>")
    r = row(tmp_path, twin_nzb_path=str(twin))
    calls = {}

    def stat(path):
        calls[path] = calls.get(path, 0) + 1
        bad = "missing" if path == r["nzb_path"] else "ok"
        return {"primary": bad, "secondary": bad}
    assert run(tmp_path, FakeState([r]), r, Reader(), stat_nzb=stat) == "unsure"
    twin.unlink()
    assert run(tmp_path, FakeState([r]), r, Reader(), stat_nzb=stat) == "gone"


def test_an_unreadable_recheck_is_unsure_not_gone(tmp_path):
    r = row(tmp_path)
    for out in ("unknown", None):
        assert run(tmp_path, FakeState([r]), r, Reader(), recheck=lambda d, rw, off, o=out: o) == "unsure"
    assert run(tmp_path, FakeState([r]), r, Reader(), recheck=lambda d, rw, off: "wrong") == "gone"


# ---- a provider's list is capped at 100 ids; an NZB on disk that is not one


def _nzb(tmp_path, n):
    """A real NZB with n segments, ids m0 ... m(n-1)."""
    segs = "".join(f'<segment bytes="1" number="{i + 1}">m{i}</segment>' for i in range(n))
    p = tmp_path / f"full{n}.nzb"
    p.write_text('<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">'
                 f'<file subject="s"><segments>{segs}</segments></file></nzb>')
    return str(p)


def _capped(tmp_path, lack):
    """stat_nzb and stat_ids over checkers shaped like nntp_stat's: each reads the real NZB on disk,
    lacks the given ids, and lists at most 100 of them (what check_ids returns)."""
    from tiering.offload import nntp_stat, qualify
    asked = []

    def answer(ids, lacking):
        ids = list(ids)
        miss = [i for i in ids if i in lacking]
        return {"total": len(ids), "missing": len(miss), "missing_ids": miss[:100]}

    class C:
        def __init__(self, lacking):
            self.lacking = set(lacking)

        def __call__(self, path):
            return answer(nntp_stat.iter_nzb_ids(path), self.lacking)

        def check_ids(self, ids):
            asked.append(len(ids))
            return answer(ids, self.lacking)
    provs = [(label, C(ids)) for label, ids in lack.items()]
    return (lambda p: qualify.stat_detail(p, provs)), (lambda ids: qualify.stat_ids(ids, provs)), asked


def _confirm(r, stat_nzb, stat_ids, recheck=lambda *a: "right", st=None):
    return lostcheck.confirm(None, r, state=st or FakeState([r]), reader=Reader(), importer=Importer(),
                             manifest_dir=None, stat_nzb=stat_nzb, stat_ids=stat_ids,
                             recheck=recheck, read_nzb=lambda p: b"")


def test_a_capped_list_is_not_taken_for_all_a_provider_lacks(tmp_path):
    """The primary lacks all 300 articles but lists only the first 100; the secondary lacks 40 later
    ones. Those 40 are on no provider: the copy is gone, whatever one chunk read says."""
    r = row(tmp_path, nzb_path=_nzb(tmp_path, 300))
    lack = {"primary": [f"m{i}" for i in range(300)], "secondary": [f"m{i}" for i in range(200, 240)]}
    stat_nzb, stat_ids, asked = _capped(tmp_path, lack)
    assert _confirm(r, stat_nzb, stat_ids) == "gone"
    assert asked and max(asked) <= 100, "asked again in parts a check can list in full"


def test_every_list_capped_asks_every_article_again_in_parts(tmp_path):
    r = row(tmp_path, nzb_path=_nzb(tmp_path, 300))
    lack = {"primary": [f"m{i}" for i in range(300)], "secondary": [f"m{i}" for i in range(100, 300)]}
    stat_nzb, stat_ids, asked = _capped(tmp_path, lack)
    assert _confirm(r, stat_nzb, stat_ids) == "gone"
    assert asked == [100, 100, 100, 100], "two providers, parts of 100, stopped at the first part lost"
    # each article on some provider, both lists capped: the chunk read decides
    lack = {"primary": [f"m{i}" for i in range(150)], "secondary": [f"m{i}" for i in range(150, 300)]}
    stat_nzb, stat_ids, asked = _capped(tmp_path, lack)
    assert _confirm(r, stat_nzb, stat_ids) == "readable"
    assert _confirm(r, stat_nzb, stat_ids, recheck=lambda *a: "wrong") == "gone"


def test_a_capped_list_with_no_way_to_ask_again_is_unsure(tmp_path):
    r = row(tmp_path, nzb_path=_nzb(tmp_path, 300))
    lack = {"primary": [f"m{i}" for i in range(300)], "secondary": [f"m{i}" for i in range(200, 240)]}
    stat_nzb, _ids, _asked = _capped(tmp_path, lack)
    assert _confirm(r, stat_nzb, None) == "unsure"


def test_an_nzb_on_disk_that_does_not_parse_is_never_gone(tmp_path):
    """No article was asked: the providers said nothing. nzb_corrupt is logged and the chunk read alone
    decides between readable and unsure."""
    for body in (b"this is not xml <", b'<?xml version="1.0"?><nzb/>'):
        r = row(tmp_path)
        open(r["nzb_path"], "wb").write(body)
        stat_nzb, stat_ids, asked = _capped(tmp_path, {"primary": [], "secondary": []})
        st = FakeState([r])
        assert _confirm(r, stat_nzb, stat_ids, recheck=lambda *a: "wrong", st=st) == "unsure"
        assert [e[1] for e in st.events] == ["nzb_corrupt"]
        assert _confirm(r, stat_nzb, stat_ids, recheck=lambda *a: "right") == "readable"
        assert asked == []


def test_stat_detail_carries_the_full_count_and_a_bad_nzb(tmp_path):
    good = _nzb(tmp_path, 300)
    stat_nzb, _ids, _a = _capped(tmp_path, {"primary": [f"m{i}" for i in range(250)], "secondary": []})
    got = stat_nzb(good)
    assert got["primary"]["missing"] == 250 and len(got["primary"]["missing_ids"]) == 100
    assert got["secondary"] == {"status": "ok", "missing_ids": [], "missing": 0}
    bad = tmp_path / "bad.nzb"
    bad.write_bytes(b"not xml <")
    got = stat_nzb(str(bad))
    assert all(v["nzb_bad"] and v["missing_ids"] is None for v in got.values())


def test_a_wrong_read_back_chunk_is_the_one_the_confirmation_reads(tmp_path):
    # the nightly read-back names its chunk in its own event; reading the first chunk of the
    # middle instead would clear a file whose bad chunk is somewhere else
    class Events:
        def events(self, db, id=None, after_seq=0):
            return [{"kind": "readback_wrong", "detail": {"offset": 5000}}]

    r = row(tmp_path)
    seen = []
    assert run(tmp_path, Events(), r, Reader(),
               recheck=lambda d, rw, off: seen.append(off) or "wrong") == "gone"
    assert seen == [5000]
