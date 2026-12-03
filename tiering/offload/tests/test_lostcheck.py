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
    verdict = run(tmp_path, st, r, Reader(missing={"/remote/old.mkv"}), imp, manifests=str(tmp_path))
    assert verdict == "readable" and imp.calls == [b"<nzb/>"]
    assert st.rows["a"]["remote_path"] == "/remote/new.mkv"
    assert "remote_reimported" in [e[1] for e in st.events]
    assert json.load(open(tmp_path / "a.json"))["remote_path"] == "/remote/new.mkv"


def test_reimport_with_another_size_is_unsure(tmp_path):
    r = row(tmp_path)
    st = FakeState([r])
    verdict = run(tmp_path, st, r, Reader(missing={"/remote/old.mkv"}, size=99))
    assert verdict == "unsure"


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
    """The runner's per-provider wiring over qualify.stat_status, with fake checkers
    (label -> number of articles missing)."""
    from tiering.offload import qualify

    def stat(path):
        return {label: qualify.stat_status(path, [(label, lambda p, m=m: {"total": 5, "missing": m})])
                for label, m in per_provider.items()}
    return stat


def test_a_copy_one_provider_has_whole_is_not_gone_with_the_real_stat_status(tmp_path):
    """The secondary lacks an article, the primary has them all: the copy reads (from the primary)."""
    r = row(tmp_path)
    stat = _real_stat({"secondary": 1, "primary": 0})
    assert run(tmp_path, FakeState([r]), r, Reader(), stat_nzb=stat,
               recheck=lambda d, rw, off: "right") == "readable"
    assert run(tmp_path, FakeState([r]), r, Reader(), stat_nzb=stat,
               recheck=lambda d, rw, off: "unknown") == "unsure"


def test_an_article_missing_on_every_provider_is_gone_with_the_real_stat_status(tmp_path):
    r = row(tmp_path)
    assert run(tmp_path, FakeState([r]), r, Reader(),
               stat_nzb=_real_stat({"secondary": 1, "primary": 2})) == "gone"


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
