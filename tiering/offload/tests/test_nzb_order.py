"""nzb_order.fix_rar_order and its wiring in restore_from_path. Synthetic names only."""
import re
import types
import xml.etree.ElementTree as ET

import pytest

from tiering.offload import ops
from tiering.offload.nzb_order import fix_rar_order
from tiering.offload.tests.test_restore import Importer, restore
from tiering.offload.tests.test_restore import e  # noqa: F401


def vint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def rar5(index, pad=b"x" * 50):
    """First segment of volume `index` (1-based): signature, CRC, main header."""
    aflags = 0x01 | (0x02 if index > 1 else 0)
    body = vint(1) + vint(0) + vint(aflags) + (vint(index - 1) if index > 1 else b"")
    return b"Rar!\x1a\x07\x01\x00" + b"\0\0\0\0" + vint(len(body)) + body + pad


def rar4_tail(index):
    flags = 0x0008 if index > 1 else 0
    blk = b"\0\0\x7b" + flags.to_bytes(2, "little") + (7 + (2 if flags else 0)).to_bytes(2, "little")
    if flags:
        blk += (index - 1).to_bytes(2, "little")
    return b"y" * 100 + blk


def rar4_head():
    return b"Rar!\x1a\x07\x00" + b"z" * 40


def make_nzb(entries, extra_before=(), extra_after=()):
    """entries: [(label, mid)]; each volume has one segment."""
    def f(subj, mid):
        return (f'<file poster="p" date="1" subject="{subj}"><groups><group>g</group></groups>'
                f'<segments><segment bytes="9" number="1">{mid}</segment></segments></file>')
    parts = [f(f'[1/3] - &quot;{n}&quot; yEnc (1/1)', m) for n, m in extra_before]
    parts += [f(f'[2/3] - &quot;set.part{lab}.rar&quot; yEnc (1/1)', m) for lab, m in entries]
    parts += [f(f'[3/3] - &quot;{n}&quot; yEnc (1/1)', m) for n, m in extra_after]
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">' + "".join(parts) + "</nzb>").encode()


def fetcher(table):
    seen = []

    def fetch(mid):
        seen.append(mid)
        return table.get(mid)
    fetch.seen = seen
    return fetch


def subjects(nzb):
    root = ET.fromstring(nzb)
    return [el.get("subject") for el in root]


def labels(nzb):
    return [re.search(r"\.part(\d+)\.rar", s).group(1) if ".rar" in s else s
            for s in subjects(nzb)]


def swapped_set():
    # 12 volumes; labels 5 and 6 are swapped, plus mixed widths in the labels
    n = 12
    true = {}
    entries = []
    for pos in range(1, n + 1):
        lab = pos
        if pos == 5:
            lab = 6
        elif pos == 6:
            lab = 5
        # the file labelled `lab` really is volume `pos`
        entries.append((f"{lab:02d}" if lab >= 10 else f"{lab:03d}" if lab > 9 else f"{lab:02d}",
                        f"m{lab}"))
        true[f"m{lab}"] = rar5(pos)
    return entries, true


def test_swapped_pairs_are_fixed_and_widths_normalised():
    entries, table = swapped_set()
    entries = [("0" + lab if len(lab) == 2 and int(lab) >= 10 else lab, m) for lab, m in entries]
    nzb = make_nzb(entries, extra_before=[("set.par2", "p1")], extra_after=[("set.nfo", "n1")])
    out, info = fix_rar_order(nzb, fetcher(table))
    assert info["changed"] is True and info["volumes"] == 12 and info["relabelled"] >= 2
    labs = labels(out)
    assert "set.par2" in labs[0] and "set.nfo" in labs[-1]  # non-volumes keep their places
    assert labs[1:-1] == [f"{i:02d}" for i in range(1, 13)]
    # the file now labelled 05 is the one whose header says volume 5
    root = ET.fromstring(out)
    mids = [el.findtext(".//{*}segment") for el in root][1:-1]
    assert [table[m] for m in mids] == [rar5(i) for i in range(1, 13)]
    assert root.tag == "{http://www.newzbin.com/DTD/2003/nzb}nzb"
    assert b"yEnc (1/1)" in out


def test_mixed_widths_only_are_normalised():
    entries = [("0" + str(i) if i >= 10 else f"{i:02d}", f"m{i}") for i in range(1, 13)]
    entries = [(f"{i:03d}" if i % 2 else f"{i:02d}", f"m{i}") for i in range(1, 13)]
    table = {f"m{i}": rar5(i) for i in range(1, 13)}
    out, info = fix_rar_order(make_nzb(entries), fetcher(table))
    assert info["changed"] is True
    assert labels(out) == [f"{i:02d}" for i in range(1, 13)]
    mids = [el.findtext(".//{*}segment") for el in ET.fromstring(out)]
    assert mids == [f"m{i}" for i in range(1, 13)]


def test_already_correct_is_byte_identical():
    entries = [(f"{i:02d}", f"m{i}") for i in range(1, 8)]
    table = {f"m{i}": rar5(i) for i in range(1, 8)}
    nzb = make_nzb(entries, extra_before=[("set.par2", "p1")])
    out, info = fix_rar_order(nzb, fetcher(table))
    assert out is nzb and info["changed"] is False


def test_one_label_width_in_true_order_is_unchanged_whatever_the_width():
    for w in (1, 3):
        nzb = make_nzb([(str(i).zfill(w), f"m{i}") for i in range(1, 8)])
        out, info = fix_rar_order(nzb, fetcher({f"m{i}": rar5(i) for i in range(1, 8)}))
        assert out is nzb and info == {"changed": False, "why": "labels already match"}


def test_a_link_that_failed_in_a_header_read_is_not_given_back_as_good(monkeypatch):
    from tiering.offload import nntp_stat, nzb_order

    class Conn:
        def body(self, mid):
            raise nntp_stat.NntpUnavailable("network", "timeout")

    given = []
    monkeypatch.setattr(nntp_stat, "take", lambda cfg, **kw: Conn())
    monkeypatch.setattr(nntp_stat, "give", lambda cfg, conn, **kw: given.append(kw))
    entries, _ = swapped_set()
    with pytest.raises(nntp_stat.NntpUnavailable):
        nzb_order.provider_fix(types.SimpleNamespace(timeout=1))(make_nzb(entries))
    assert given == [{"ok": False, "priority": False, "network": True}]


def test_missing_article_leaves_it_unchanged():
    entries = [(f"{i:02d}", f"m{i}") for i in range(1, 5)]
    entries[1], entries[2] = (entries[2][0], "m2"), (entries[1][0], "m3")
    table = {f"m{i}": rar5(i) for i in range(1, 5)}
    del table["m3"]
    nzb = make_nzb(entries)
    out, info = fix_rar_order(nzb, fetcher(table))
    assert out == nzb and info["changed"] is False and info["why"]


def test_duplicate_index_leaves_it_unchanged():
    entries = [(f"{i:02d}", f"m{i}") for i in range(1, 5)]
    table = {f"m{i}": rar5(i) for i in range(1, 5)}
    table["m4"] = rar5(3)
    nzb = make_nzb(entries)
    out, info = fix_rar_order(nzb, fetcher(table))
    assert out == nzb and info["changed"] is False


def test_no_rar_set_is_unchanged():
    nzb = make_nzb([], extra_before=[("a.mkv", "a1")], extra_after=[("b.par2", "b1")])
    f = fetcher({})
    out, info = fix_rar_order(nzb, f)
    assert out == nzb and info == {"changed": False, "why": "no rar set"} and f.seen == []
    one = make_nzb([("01", "m1")])
    assert fix_rar_order(one, f)[1]["why"] == "no rar set"


def test_garbage_and_unknown_headers_never_raise():
    entries = [(f"{i:02d}", f"m{i}") for i in range(1, 4)]
    table = {f"m{i}": b"not a rar" for i in range(1, 4)}
    nzb = make_nzb(entries)
    assert fix_rar_order(nzb, fetcher(table))[0] == nzb
    assert fix_rar_order(b"<nzb", fetcher({}))[0] == b"<nzb"

    def boom(mid):
        raise OSError("down")
    assert fix_rar_order(nzb, boom)[0] == nzb


def test_rar4_set_is_read_from_the_tails():
    entries = [("01", "h1"), ("02", "h3"), ("03", "h2")]  # 02 and 03 swapped
    table = {}
    for i in (1, 2, 3):
        table[f"h{i}"] = rar4_head() + rar4_tail(i)
    f = fetcher(table)
    out, info = fix_rar_order(make_nzb(entries), f)
    assert info == {"changed": True, "relabelled": 2, "volumes": 3}
    mids = [el.findtext(".//{*}segment") for el in ET.fromstring(out)]
    assert mids == ["h1", "h2", "h3"]
    assert len(f.seen) <= 6


def test_rar4_multi_segment_reads_first_and_last():
    def f(subj, segs):
        s = "".join(f'<segment bytes="9" number="{n}">{m}</segment>' for n, m in segs)
        return f'<file subject="{subj}"><segments>{s}</segments></file>'
    nzb = ('<nzb>' + f('&quot;s.part2.rar&quot; yEnc', [(2, "b2"), (1, "b1")])
           + f('&quot;s.part1.rar&quot; yEnc', [(1, "a1"), (2, "a2")]) + '</nzb>').encode()
    table = {"a1": rar4_head(), "a2": rar4_tail(2), "b1": rar4_head(), "b2": rar4_tail(1)}
    out, info = fix_rar_order(nzb, fetcher(table))
    # the file labelled part2 has volume 1's tail and vice versa
    assert info["changed"] is True
    assert subjects(out) == ['"s.part1.rar" yEnc', '"s.part2.rar" yEnc']  # the set's own width
    assert [el.findtext(".//segment") for el in ET.fromstring(out)] == ["b2", "a1"]


def test_restore_passes_fixed_bytes_to_the_importer(e):  # noqa: F811
    imp = Importer()
    seen = []

    def fix(raw):
        seen.append(raw)
        return b"<fixed/>", {"changed": True, "relabelled": 2, "volumes": 9}
    assert restore(e, importer=imp, fix_nzb=fix).ok
    assert seen == [b"<nzb/>"] and [r for r, _ in imp.calls] == [b"<fixed/>"]
    ev = [x for x in ops.st.events(e.db, e_id()) if x["kind"] == "restore_nzb_order"]
    assert ev and "relabelled" in str(ev[-1])


def e_id():
    from tiering.offload.tests.test_ops import ID
    return ID


def test_raising_fix_nzb_still_imports_the_original(e):  # noqa: F811
    imp = Importer()

    def boom(raw):
        raise RuntimeError("x")
    assert restore(e, importer=imp, fix_nzb=boom).ok
    assert [r for r, _ in imp.calls] == [b"<nzb/>"]
    ev = [x for x in ops.st.events(e.db, e_id()) if x["kind"] == "restore_nzb_order"]
    assert "RuntimeError" in str(ev[-1])
