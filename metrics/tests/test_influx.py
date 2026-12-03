import os

import influx as ix


def test_line_format_types_and_sorting():
    ln = ix.make_line("m", {"b": "2", "a": "1"}, {"i": 5, "f": 1.5, "z": 0.0, "s": 'x"y'}, 123)
    assert ln == 'm,a=1,b=2 f=1.5,i=5i,s="x\\"y",z=0.0 123'


def test_tag_escaping_and_empty_tags_dropped():
    ln = ix.make_line("my meas", {"idx": "a b,c=d", "none": "", "n": None}, {"v": 1}, 1)
    assert ln == "my\\ meas,idx=a\\ b\\,c\\=d v=1i 1"


def test_unrepresentable_fields_and_no_fields():
    assert ix.make_line("m", {}, {"a": None, "b": float("nan"), "c": float("inf")}, 1) is None
    assert ix.make_line("m", {}, {"a": None, "b": 2}, 1) == "m b=2i 1"


def test_bool_and_num_coercion():
    assert ix.fmt_field(True) == "t"
    assert ix.fnum("1.5") == 1.5 and ix.fnum("x") is None and ix.fnum(True) is None
    assert ix.inum("7") == 7 and ix.inum(None) is None


def test_slot_ns_is_idempotent_within_slot():
    assert ix.slot_ns(1000.9, 300) == ix.slot_ns(1199.0, 300) == 900 * 1_000_000_000


def test_hash_offset_is_stable_and_sub_second():
    a = ix.hash_offset_ns("abc")
    assert a == ix.hash_offset_ns("abc") and 0 <= a < 1_000_000_000
    assert a != ix.hash_offset_ns("abd")


def test_line_shape_gives_keys_only():
    ln = ix.make_line("m", {"a b": "x,y", "c": "1"}, {"f": 1, "g": 2.0}, 5)
    assert ix.line_shape(ln) == ("m", ["a b", "c"], ["f", "g"])


class FakeWriter:
    def __init__(self, results):
        self.results, self.bodies = list(results), []

    def write(self, body):
        self.bodies.append(body)
        return self.results.pop(0) if self.results else ("ok", "")


def test_spool_written_before_flush_and_in_order(tmp_path):
    sp = ix.Spool(tmp_path / "s")
    sp.add(["a 1i 1"])
    sp.add(["b 1i 2"])
    assert len(sp.files()) == 2
    w = FakeWriter([])
    sent, err = sp.flush(w, 100.0)
    assert (sent, err) == (2, None)
    assert w.bodies == ["a 1i 1", "b 1i 2"] and sp.files() == []


def test_spool_failure_keeps_files_and_backs_off(tmp_path):
    sp = ix.Spool(tmp_path / "s")
    sp.add(["a 1i 1"])
    sp.add(["b 1i 2"])
    w = FakeWriter([("retry", "HTTP 503")])
    sent, err = sp.flush(w, 100.0)
    assert sent == 0 and err == "HTTP 503" and len(sp.files()) == 2
    assert w.bodies == ["a 1i 1"]                      # stopped at the first failure
    _s, err2 = sp.flush(w, 101.0)
    assert err2.startswith("backoff") and len(w.bodies) == 1
    sent, err3 = sp.flush(w, 100.0 + 31)
    assert (sent, err3) == (2, None)
    assert w.bodies[1:] == ["a 1i 1", "b 1i 2"]


def test_spool_rejected_batch_moved_aside(tmp_path):
    sp = ix.Spool(tmp_path / "s")
    sp.add(["a 1i 1"])
    sent, err = sp.flush(FakeWriter([("rejected", "HTTP 422")]), 1.0)
    assert (sent, err) == (0, None) and sp.files() == []
    assert len(os.listdir(tmp_path / "s" / "rejected")) == 1


def test_spool_cap_drops_oldest(tmp_path):
    sp = ix.Spool(tmp_path / "s", max_bytes=50)
    sp.add(["x" * 40])
    sp.add(["y" * 40])
    dropped = sp.add(["z" * 40])
    assert dropped == 1 and len(sp.files()) == 1


def test_spool_sequence_survives_new_instance(tmp_path):
    ix.Spool(tmp_path / "s").add(["a 1i 1"])
    sp = ix.Spool(tmp_path / "s")
    sp.add(["b 1i 2"])
    assert [os.path.basename(f) for f in sp.files()] == ["000000000001.lp", "000000000002.lp"]
