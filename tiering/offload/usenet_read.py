"""Byte ranges of a posted file, read straight from a provider and checked by CRC.

qualify reads the remote copy back through AltMount. When a chunk comes back wrong on
every read, that is either a copy that is not ``L`` or AltMount serving wrong bytes for
a while (seen live: the same wrong bytes for several seconds under concurrent range
reads, on articles whose CRC-checked bytes are ``L``'s). ``UsenetFile.read`` settles
which: it fetches the articles that cover the range with BODY, decodes them, checks each
part's CRC32 and returns the bytes the upload really holds.

It only answers for an upload that holds the file's bytes at a place it can prove: a
file posted itself (yEnc size is the local size), or one STORED (method 0, unencrypted)
in a RAR volume set (RAR5 or RAR 1.5-4.x; named ``.partN.rar``, or ``.rar``, ``.r00``,
``.r01``...), whose headers must say exactly where each volume's slice sits. Parts must be
of one size (all but the last). Compressed or encrypted sets, obfuscated names and
anything else unexpected is "cannot tell", and so is a provider that cannot be asked.
Bytes are never returned from a guessed position (a lenient read, whose caller checks the bytes,
takes a volume whose first part is lost at its predicted one).
"""
from __future__ import annotations

import contextlib
import io
import os
import re
import secrets
import struct
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from xml.etree.ElementTree import ParseError, iterparse

from . import nntp_stat, pacing
from .nntp_stat import NntpUnavailable, ProviderCfg, _Conn, side_file

RAR5_SIG = b"Rar!\x1a\x07\x01\x00"
RAR4_SIG = b"Rar!\x1a\x07\x00"
MAX_VOLUMES = 2000  # the volume number is a vint of at most two bytes up to 16383: see _span
FIRST_KEEP = 128  # first parts a file keeps in memory (~0.7 MB each); an older one is fetched again

RAR_TAIL_MAX = 1 << 20  # bytes after L in a volume we fetch to rebuild it: an end header, not other files
PAR2_MAX_PARTS = 64  # articles of a par2 index (~45 MB): a bigger one is not an index
MAX_FILES_PROBED = 3  # NZB files (largest first) whose first part is fetched to find L
_T = bytes((i - 42) & 0xFF for i in range(256))


class CannotTell(Exception):
    """The range cannot be read from the provider. Never a verdict on the copy."""


class Permanent(CannotTell):
    """An article that is there but damaged, or an upload whose layout no later try will change."""


class Damaged(Permanent):
    """An article that came whole but is not what was posted: a wrong CRC32 or length."""


class NoConnection(CannotTell):
    """No provider connection came free in time: busy, not a verdict, and not remembered."""


class ProviderDown(CannotTell):
    """The providers could not be asked: an outage, not a verdict on the upload."""


class ArticleMissing(CannotTell):
    """An article of the range is not on the provider; the posted file itself was found."""


class Checked(bytes):
    """Bytes with their own proof: every article of them passed its CRC32, its size and its place in the file."""


def _kv(line: bytes) -> dict:
    """``=ybegin part=1 total=9 line=128 size=123 name=a b.mkv`` -> {"part": "1", ...}.
    ``name`` is last and may hold spaces, so it is cut off first."""
    s = line.decode("latin-1")
    head, sep, name = s.partition(" name=")
    out = {}
    for tok in head.split()[1:]:
        k, eq, v = tok.partition("=")
        if eq:
            out[k] = v
    if sep:
        out["name"] = name
    return out


def ydecode(lines: list[bytes]) -> tuple[dict, bytes]:
    """Decode one yEnc part. Returns (info, data) where info holds size, part, begin and
    end (1-based, inclusive) and the part's CRC32 when the poster gave one. Raises
    CannotTell when the part is malformed or its CRC is wrong."""
    begin = part = end = None
    out = bytearray()
    for ln in lines:
        if ln.startswith(b"=ybegin "):
            begin = _kv(ln)
        elif ln.startswith(b"=ypart "):
            part = _kv(ln)
        elif ln.startswith(b"=yend"):
            end = _kv(ln)
            break
        elif begin is not None:
            i = 0
            while True:
                j = ln.find(b"=", i)
                if j < 0:
                    out += ln[i:].translate(_T)
                    break
                out += ln[i:j].translate(_T)
                if j + 1 < len(ln):
                    out.append((ln[j + 1] - 106) & 0xFF)
                i = j + 2
    if begin is None or end is None:
        raise Permanent("not a whole yEnc part")
    try:
        size = int(begin["size"])
        b, e = (int(part["begin"]), int(part["end"])) if part else (1, size)
        if e - b + 1 != len(out) or ("size" in end and int(end["size"]) != len(out)):
            raise Damaged("part length")
        crc = end.get("pcrc32") or (end.get("crc32") if part is None else None)
        if crc is None:
            raise Permanent("no part crc")
        if zlib.crc32(out) != int(crc, 16):
            raise Damaged("part crc")
    except (KeyError, ValueError, TypeError):
        raise Permanent("bad yEnc header") from None
    return {"size": size, "begin": b, "end": e}, bytes(out)


def nzb_files(nzb_bytes: bytes) -> list[list[str]]:
    """Each NZB file's message-ids in part order, largest file first."""
    return [ids for _, ids in nzb_entries(nzb_bytes)]


def nzb_entries(nzb_bytes: bytes) -> list[tuple[str, list[str]]]:
    """Each NZB file's (subject, message-ids in part order), largest first. A file whose
    numbers are not 1..n is left out: its parts cannot be placed."""
    files = []
    try:
        segs: list = []
        subject = ""
        for ev, el in iterparse(io.BytesIO(nzb_bytes), events=("start", "end")):
            tag = el.tag.rsplit("}", 1)[-1]
            if ev == "start" and tag == "file":
                segs, subject = [], el.get("subject") or ""
            elif ev == "end" and tag == "segment":
                t = (el.text or "").strip()
                try:
                    segs.append((int(el.get("number", "0")), int(el.get("bytes", "0")), t))
                except ValueError:
                    segs.append((0, 0, t))
            elif ev == "end" and tag == "file":
                segs.sort()
                if segs and [s[0] for s in segs] == list(range(1, len(segs) + 1)) and \
                        all(s[2] for s in segs):
                    files.append((sum(s[1] for s in segs), subject, [s[2] for s in segs]))
                el.clear()
    except ParseError:
        return []
    files.sort(key=lambda f: -f[0])
    return [(subj, ids) for _, subj, ids in files]


PAR2 = re.compile(r"\.par2|\.vol\d+[+-]\d+", re.I)
_SURE_PAR2 = re.compile(r"\.par2(?![\w.-])", re.I)
_PARTS = re.compile(r"\(\d+/(\d+)\)")
_BESIDE = re.compile(r"(?<![a-z0-9])sample(?![a-z0-9])|\.(srs|srt|sub|idx)(?![\w.-])", re.I)


def film_data(subject) -> bool:
    """False for a file that by its name surely holds none of the film: PAR2 and side files (nfo, pictures). A play never
    reads those and most uploads lack an article of one, so only the rest decides whether an upload is whole."""
    name = (re.findall(r'"([^"]+)"', subject or "") or [subject or ""])[-1]
    return not (_SURE_PAR2.search(name) or side_file(subject))


def _film_files(nzb_bytes: bytes, size: int | None = None) -> list[tuple[str, list]]:
    """(subject, [(part number, named bytes, message-id)]) of each file with film data, the biggest first. What looks like a
    sample, subtitles or PAR2 by a word in its name can be the film itself, so it is left out only when the other files
    name at least the film's `size`. ParseError: no NZB."""
    def number(x):
        return int(x) if (x or "").strip().isdigit() else 0
    files = []
    for _, el in iterparse(io.BytesIO(nzb_bytes)):
        if el.tag.rsplit("}", 1)[-1] == "file" and film_data(el.get("subject")):
            files.append((el.get("subject") or "", sorted((number(s.get("number")), number(s.get("bytes")), (s.text or "").strip())
                                                          for s in el.iter() if s.tag.rsplit("}", 1)[-1] == "segment")))
    files.sort(key=lambda f: -_named(f))
    rest = [f for f in files if not (PAR2.search(f[0]) or _BESIDE.search(f[0]))]
    return rest if size and sum(map(_named, rest)) >= size else files


def _named(f) -> int:
    return sum(b for _, b, _ in f[1])


def film_ids(nzb_bytes: bytes, size: int | None = None) -> list[str]:
    """The articles of an upload's film data."""
    return [i for _, segs in _film_files(nzb_bytes, size) for *_, i in segs]


def _posted_name(subject: str) -> str:
    q = re.search(r'"([^"]+)"', subject)
    return q.group(1) if q else subject.strip()


def volume_no(subject: str) -> int | None:
    """Which volume of a RAR set a posted file is, from its name: ".partN.rar" is volume N; the old naming runs ".rar",
    ".r00", ".r01"..."""
    from .rar_peek import _BARE, _PART  # lazy: rar_peek imports ydecode from here
    name = _posted_name(subject)
    m, r = _PART.search(name), re.search(r"\.r(\d{2})$", name, re.I)
    return int(m.group(1)) if m else 1 if _BARE.search(name) else 2 + int(r.group(1)) if r else None


def _sizes_prove(files, size) -> bool:
    """The named sizes show that the upload holds the whole film of `size` bytes, whatever the subjects count (some
    posters write random counts). Parts that are all exactly equal, but for each file's last, are named with their
    decoded sizes (encoded ones vary, and run 2 to 3 % higher): then a part left out makes the sum smaller than the film,
    unless the RARs' own headers, recovery data or subtitles in them make up for it. So all files but one must be equally
    big, as a set's volumes are (the last one's end is for spot_check to see), no volume may be left out or come twice, and a sum one part
    or more above the film proves nothing."""
    parts = [[b for _, b, _ in segs] for _, segs in files]
    full = {b for p in parts for b in p[:-1]}
    sums = [sum(p) for p in parts]
    vols = [v for s, _ in files if (v := volume_no(s)) is not None]
    return len(full) == 1 and max(p[-1] for p in parts) <= min(full) and 0 <= sum(sums) - size < min(full) \
        and max(map(sums.count, sums)) >= len(sums) - 1 and sorted(vols) == list(range(1, len(vols) + 1))


SMALLER = "the NZB's film data is smaller than the film"  # by AltMount's reading of an import's size, unless it is our own file


def nzb_gap(nzb_bytes: bytes, size: int | None = None, counts: bool = True) -> str:
    """Why the NZB does not name every part of its film data, or "": a file's numbers are not 1..n, all of it is smaller than
    the film (`size`, when it is known), or a subject counts another number of parts and the sizes do not prove that wrong
    (not asked without `counts`)."""
    try:
        files = _film_files(nzb_bytes, size)
    except ParseError:
        return "the NZB cannot be read"
    if not files:
        return "the NZB names no film data"
    if holes := sum(not segs or [n for n, *_ in segs] != list(range(1, len(segs) + 1)) or not all(i for *_, i in segs) for _, segs in files):
        return f"the NZB leaves out parts of {holes} of its {len(files)} film data files"
    if size and sum(map(_named, files)) < size:
        return SMALLER
    for subject, segs in files if counts else ():
        said = _PARTS.findall(subject)
        if said and int(said[-1]) not in (0, len(segs)):
            return "" if size and _sizes_prove(files, size) else f"the NZB names {len(segs)} of a file's {said[-1]} parts"
    return ""


def spot_check(nzb_bytes: bytes, cfgs, conn_factory=_Conn, pool: bool = False, size: int | None = None) -> str:
    """Why this upload is no good, from a few articles each provider is made to send (start, middle, end and three
    random places of the film data, and the last part of its biggest and its smallest file, which must be that file's end),
    or "": each one's yEnc checksum was right. CannotTell: a provider did not answer.
    `pool`: an article any one of them sends right is right, as a play reads them. `size`: the film's, when it is known."""
    if nzb_gap(nzb_bytes, counts=False):
        return "the NZB leaves out parts of a file"
    film = _film_files(nzb_bytes, size)
    ids = [i for _, segs in sorted(film) for *_, i in segs]
    at = sorted({0, len(ids) // 2, len(ids) - 1, *(secrets.randbelow(len(ids)) for _ in range(3))})
    for cfg, *alts in [cfgs] if pool else [[c] for c in cfgs]:
        f = UsenetFile(nzb_bytes, cfg, 0, conn_factory, alts=alts)
        try:
            for i in at:
                f.fetch_parts([ids[i]])
            for i in {film[0][1][-1][2], film[-1][1][-1][2]}:
                f.fetch_parts([i], to_end=True)
        except ArticleMissing:
            return "a provider lacks an article it says it has"
        except Permanent as e:
            return f"an article is damaged ({e})"
        finally:
            f.close()
    return ""


def rar5_head(data: bytes, size: int | None = None) -> dict:
    """First file header of a RAR5 volume's first part, strictly parsed (header CRCs
    checked): volume number (0 when the field is absent), name, unpacked size, split
    flags, and where its data sits (offset, size). Raises CannotTell for anything not
    plainly a stored, unencrypted, non-directory file in a volume set. ``size``: the file
    wanted; up to two small whole files packed in front of it (a cover image) are stepped over."""
    from .rar_peek import _vint  # lazy: rar_peek imports ydecode from here
    if not data.startswith(RAR5_SIG):
        raise CannotTell("not a RAR5 volume")
    i, out = len(RAR5_SIG), {}
    for want in (1, 2, 2, 2):
        try:
            crc = int.from_bytes(data[i:i + 4], "little")
            hsize, j = _vint(data, i + 4)
            end = j + hsize
            typ, k = _vint(data, j)
            flags, k = _vint(data, k)
            extra = dsize = 0
            if flags & 1:
                extra, k = _vint(data, k)
            if flags & 2:
                dsize, k = _vint(data, k)
            if end > len(data) or extra > hsize or zlib.crc32(data[i + 4:end]) != crc:
                raise CannotTell("rar header")
            if typ != want:
                raise CannotTell("rar block order")
            if want == 1:
                af, k = _vint(data, k)
                out["vol"] = _vint(data, k)[0] if af & 2 else 0
                i = end + dsize
                continue
            ff, k = _vint(data, k)
            usize, k = _vint(data, k)
            _attr, k = _vint(data, k)
            k += (4 if ff & 2 else 0) + (4 if ff & 4 else 0)
            comp, k = _vint(data, k)
            _os, k = _vint(data, k)
            nlen, k = _vint(data, k)
            area, p = data[end - extra:end], 0
            while p < len(area):
                sz, p2 = _vint(area, p)
                if sz == 0 or _vint(area, p2)[0] == 0x01:
                    raise CannotTell("rar extra record")
                p = p2 + sz
        except (TypeError, IndexError):  # _vint returned None / ran off the bytes
            raise CannotTell("rar header") from None
        if size not in (None, usize) and not flags & 24 and end + dsize < len(data):
            i = end + dsize
            continue
        if ff & 9 or comp >> 7 & 7 or not flags & 2 or nlen == 0 or k + nlen > end:
            raise CannotTell("rar not stored")
        out.update(name=data[k:k + nlen], usize=usize, before=bool(flags & 8),
                   after=bool(flags & 16), doff=end, dsize=dsize)
        return out
    raise CannotTell("rar block order")


def rar4_head(data: bytes) -> dict:
    """``rar5_head`` for a RAR 1.5-4.x volume: the marker, the main header and the file header
    that must follow it, CRC-checked. The format numbers no volumes (``vol`` is None: the file
    names order them). CannotTell for anything but a stored, unencrypted, non-directory file."""
    if not data.startswith(RAR4_SIG):
        raise CannotTell("not a RAR volume")
    try:
        i, blocks = len(RAR4_SIG), []
        for want in (0x73, 0x74):
            crc, typ, flags, size = struct.unpack_from("<HBHH", data, i)
            if typ != want or size < 13 or i + size > len(data) or zlib.crc32(data[i + 2:i + size]) & 0xFFFF != crc:
                raise CannotTell("rar header")
            blocks.append((i, flags, size))
            i += size
        if blocks[0][1] & 0x0080:
            raise CannotTell("rar headers encrypted")
        i, flags, size = blocks[1]
        pack, unp, _os, _crc, _time, _ver, method, nlen, _attr = struct.unpack_from("<IIBIIBBHI", data, i + 7)
        k = i + 32
        if flags & 0x100:
            hp, hu = struct.unpack_from("<II", data, k)
            pack, unp, k = pack + (hp << 32), unp + (hu << 32), k + 8
    except struct.error:
        raise CannotTell("rar header") from None
    if flags & 0x0004 or flags & 0xE0 == 0xE0 or method != 0x30 or nlen == 0 or k + nlen > i + size:
        raise CannotTell("rar not stored")
    return {"vol": None, "name": data[k:k + nlen], "usize": unp, "before": bool(flags & 1),
            "after": bool(flags & 2), "doff": i + size, "dsize": pack}


def rar_head(data: bytes, size: int | None = None) -> dict:
    """The first file header of a RAR5 or RAR4 volume's first part (``rar5_head``, ``rar4_head``)."""
    return rar4_head(data) if data.startswith(RAR4_SIG) else rar5_head(data, size)

# A provider that could not be reached is not dialed again for this long: every article would
# otherwise pay its connect timeout, and one outage would end the reader for the others.
DOWN_HOLD = 300.0
FILE_CONNS = max(1, int(os.environ.get("TIERING_USENET_FILE_CONNS", "4")))  # connections one file holds per provider

# Every UsenetFile in the process shares a provider's cfg.conns links through nntp_stat's budget.


class UsenetFile:
    """``read(off, n)`` -> the posted file's bytes at [off, off + n), from up to FILE_CONNS
    connections per provider (opened on use, shared by threads, and by the process under the
    provider's cfg.conns). Raises CannotTell when it cannot answer. ``priority``: a player is
    waiting on this reader; the others may not take the provider's last two connections."""

    def __init__(self, nzb_bytes: bytes, cfg: ProviderCfg, size: int, conn_factory=_Conn, alts=(),
                 priority: bool = False, gives_way: bool = False):
        """``alts``: other providers, asked for an article the first lacks or holds damaged: the
        range is whatever the providers hold between them, as AltMount reads it.
        ``gives_way``: a check's reader, which waits before each article while somebody watches."""
        self.nzb_bytes, self.size = nzb_bytes, size
        self.cfgs = (cfg, *alts)
        self.conn_factory, self.priority, self.gives_way = conn_factory, priority, gives_way
        # the file's shared state below; not held across a pooled fetch, except by _reorder (a RAR set's
        # order must be known before any read is planned) and fetch_parts; nothing _parts calls takes it
        self.mu = threading.Lock()
        self.sem = [threading.Semaphore(FILE_CONNS) for _ in self.cfgs]  # links this file holds at once
        self.fmu = threading.Lock()  # guards `failed`
        self.tl = threading.local()  # the deadline of the read this thread serves
        self.closed = False
        self.ids: list[str] | None = None  # the file's parts, once found
        self.part = 0  # bytes per part (all but the last)
        self.vols: list[list[str]] | None = None  # a RAR5 set's volumes, once found
        self.first: dict = {}  # message-id -> decoded first part of a probed file or volume (_keep)
        self.num: dict = {}  # message-id of a volume's first part -> its RAR5 header number (0-based)
        self.ordered = False  # the set was put in header-number order
        self.lay: dict = {}  # volume index -> (ids, part size, volume size, start, off, len)
        self.failed = None  # why it cannot answer, once known (written under fmu)
        self.down: list = [(0.0, None)] * len(self.cfgs)  # per provider: (held until, its error); a slot is replaced whole

    def _fail(self, why: str, keep: bool = False):
        with self.fmu:
            if not (keep and self.failed):
                self.failed = why

    @contextlib.contextmanager
    def _deadline(self, dl: float | None = None):
        """One deadline for every wait for a link in this call (cfg.timeout from its start)."""
        old = getattr(self.tl, "dl", None)
        if dl is None:
            dl = old if old is not None else time.monotonic() + max(c.timeout for c in self.cfgs)
        self.tl.dl = dl
        try:
            yield dl
        finally:
            self.tl.dl = old

    def _take(self, i: int, fresh: bool = False):
        """A link to provider i from the shared budget, with this file holding at most FILE_CONNS.
        NoConnection (a CannotTell) when none came free before the read's deadline."""
        cfg = self.cfgs[i]
        dl = getattr(self.tl, "dl", None)
        if dl is None:
            dl = time.monotonic() + cfg.timeout
        if self.closed:
            raise CannotTell("closed")
        if not self.sem[i].acquire(timeout=max(0.0, dl - time.monotonic())):
            raise NoConnection("no provider connection free")
        try:
            if self.closed:
                raise CannotTell("closed")
            return nntp_stat.take(cfg, priority=self.priority, deadline=dl, factory=self.conn_factory, fresh=fresh)
        except nntp_stat.NoConnection:
            self.sem[i].release()
            raise NoConnection("no provider connection free") from None
        except BaseException:
            self.sem[i].release()
            raise

    def _give(self, i: int, c, ok: bool, network: bool = False):
        """A link comes back, once. One that failed, or that comes back after close(), is closed."""
        try:
            nntp_stat.give(self.cfgs[i], c, ok=ok and not self.closed, priority=self.priority,
                           network=network, factory=self.conn_factory)
        finally:
            self.sem[i].release()

    def _body(self, i: int, mid: str) -> list[bytes]:
        try:
            return self._body_once(i, mid)
        except NntpUnavailable as e:
            self.down[i] = (time.monotonic() + DOWN_HOLD, e)
            raise

    def _body_once(self, i: int, mid: str) -> list[bytes]:
        for attempt in range(2):  # a dropped link gets one fresh connection
            c = self._take(i, fresh=bool(attempt))  # the retry never takes another idle link: it may be as stale
            try:
                lines = c.body(mid)
            except NntpUnavailable as e:
                self._give(i, c, False, network=e.kind == "network")
                if e.kind != "network" or attempt:
                    raise
                continue
            except BaseException:
                self._give(i, c, False)
                raise
            self._give(i, c, True)
            if getattr(self.tl, "dl", None) is not None:  # progress: the next wait for a link gets a fresh budget
                self.tl.dl = time.monotonic() + max(x.timeout for x in self.cfgs)
            if lines is None:
                raise ArticleMissing("article not on the provider")
            return lines
        raise CannotTell("unreachable")

    def _part(self, mid: str):
        """One article, decoded and CRC-checked, from the first provider that holds it whole: one
        that lacks it, holds it damaged or cannot be reached hands it to the next."""
        if self.gives_way:
            t = time.monotonic()
            pacing.give_way()
            if getattr(self.tl, "dl", None) is not None:  # the wait for a viewer is none for a link
                self.tl.dl += time.monotonic() - t
        damaged = busy = down = None
        for i in range(len(self.cfgs)):
            if self.down[i][0] > time.monotonic():
                down = down or self.down[i][1]
                continue
            try:
                return ydecode(self._body(i, mid))
            except ArticleMissing:
                pass
            except Permanent as e:
                damaged = damaged or e
            except CannotTell as e:
                busy = busy or e
            except NntpUnavailable as e:
                down = down or e
        if busy:
            raise busy
        if down:  # a provider that was not asked may hold it whole: no verdict on the article yet
            raise down
        if damaged:
            raise damaged
        raise ArticleMissing("article not on any provider")

    def _parts(self, mids: list[str]) -> list:
        """``_part`` of each id, fetched side by side (up to FILE_CONNS), in order. The first
        failure in order is the one raised, as a one-by-one read would."""
        if len(mids) < 2 or FILE_CONNS < 2:
            return [self._part(m) for m in mids]
        with self._deadline() as dl:
            box = [dl]  # this read's deadline, shared by the worker threads

            def one(m):
                with self._deadline(box[0]):
                    try:
                        return self._part(m)
                    finally:  # a body that arrived moved it on: the parts started after this one wait by that
                        box[0] = max(box[0], self.tl.dl)
            with ThreadPoolExecutor(min(FILE_CONNS, len(mids))) as ex:
                try:
                    futs = [ex.submit(one, m) for m in mids]
                except RuntimeError:  # no thread could start: one by one still answers
                    futs = None
                if futs is not None:
                    try:
                        return [f.result() for f in futs]
                    except BaseException:
                        for f in futs:
                            f.cancel()
                        raise
            return [self._part(m) for m in mids]

    def _find(self):
        entries = nzb_entries(self.nzb_bytes)
        for subj, ids in entries[:MAX_FILES_PROBED]:
            try:
                info, data = self._first(ids[0])  # cached: a RAR set's probed volumes are reused
            except (ArticleMissing, Permanent):
                if not re.search(r"\.r(ar|\d\d)\b", subj, re.I):
                    raise
                continue  # a volume is not the file itself: _volume says what its loss costs
            if info["size"] != self.size:
                continue
            if info["begin"] != 1 or not data:
                raise CannotTell("first part does not start the file")
            p = len(data)
            if (len(ids) - 1) * p >= self.size or len(ids) * p < self.size:
                raise CannotTell("parts are not one size")
            self.ids, self.part = ids, p
            return
        self._find_rar(entries)

    def _keep(self, mid: str, part):
        self.first[mid] = part
        if len(self.first) > FIRST_KEEP:
            del self.first[next(iter(self.first))]  # the oldest

    def _first(self, mid: str):
        if mid not in self.first:
            self._keep(mid, self._part(mid))
        return self.first[mid]

    def _find_rar(self, entries):
        """The NZB's ``.partN.rar`` files as volumes 1..V; the local file stored in them."""
        vols = []
        for subj, ids in entries:
            name, n = _posted_name(subj), volume_no(subj)
            if n is not None:
                vols.append((n, ids, re.sub(r"(\.part\d+)?\.r(ar|\d{2})$", "", name, flags=re.I).lower()))
        if sorted(v[0] for v in vols) != list(range(1, len(vols) + 1)):
            # a second RAR beside the set (subtitles, a sample) is one more volume 1: the set of the
            # largest file alone, and its headers still have to name a stored file of this size
            vols = [v for v in vols if v[2] == vols[0][2]]
        vols.sort(key=lambda v: v[0])
        if not vols:  # what the NZB lists, the same on every try: Permanent
            raise Permanent("no posted file of this size")
        if [v[0] for v in vols] != list(range(1, len(vols) + 1)) or len(vols) > MAX_VOLUMES:
            raise Permanent("rar volumes are not 1..V")
        self.vols, self.ordered = [v[1] for v in vols], False
        try:
            self._heads()
            for k in range(min(len(self.vols), 2)):
                self._volume(k)
        except BaseException:
            self.vols = None  # no half-found set: the next read finds again
            raise

    def _head(self, v: int) -> dict:
        mid = self.vols[v][0]
        h = rar_head(self._first(mid)[1], self.size)
        if h["vol"] is not None:
            self.num[mid] = h["vol"]
        return h

    def _heads(self):
        """head1/d1/h2/d2 from positions 0 and 1; a RAR5 number that disagrees with the position
        puts the set in header order first."""
        h1, v = self._head(0), len(self.vols)
        h2 = self._head(1) if v > 1 else None
        if not self.ordered and (h1["vol"] or (h2 and h2["vol"] not in (None, 1))):
            return self._reorder()
        if h1["vol"] or h1["usize"] != self.size or h1["before"] or h1["after"] != (v > 1):
            raise CannotTell("rar first volume")
        self.head1, self.d1 = h1, h1["dsize"]
        if v == 1:
            if self.d1 != self.size:
                raise CannotTell("rar data size")
        else:
            self.h2, self.d2, self.numbered = h2["doff"], h2["dsize"], h2["vol"] is not None
            if self.d2 <= 0 or self._span(v - 1)[0] >= self.size:
                raise CannotTell("rar data size")

    def _reorder(self):
        """The posted names gave some volumes each other's; order them by their own RAR5 header
        numbers (first parts fetched side by side, only those not yet seen), once."""
        todo = [ids[0] for ids in self.vols if ids[0] not in self.num]
        for i in range(0, len(todo), FILE_CONNS):  # each batch gets a fresh deadline: a long set is many rounds
            with self._deadline(time.monotonic() + max(c.timeout for c in self.cfgs)):
                for mid, part in zip(todo[i:i + FILE_CONNS], self._parts(todo[i:i + FILE_CONNS])):
                    self._keep(mid, part)
                    self.num[mid] = rar_head(part[1])["vol"]
        self.ordered = True  # only now: a failed fetch leaves the reorder to be tried again
        by = {self.num.get(ids[0]): ids for ids in self.vols}
        if sorted(by, key=lambda n: -1 if n is None else n) != list(range(len(self.vols))):
            raise CannotTell("rar volume numbers are not 0..V-1")
        self.vols = [by[n] for n in range(len(self.vols))]
        self._heads()  # lay keeps its entries: each was checked by its own number at its own position

    def _span(self, v: int):
        """Predicted (start in the file, data offset in the volume, data length) of volume v.
        RAR5 volumes are all one size, and from number 128 on the number in the header takes a
        second byte: one byte less of the file in each."""
        if v == 0:
            return 0, self.head1["doff"], self.d1
        wide = self.numbered and v >= 128
        start = self.d1 + (v - 1) * self.d2 - (v - 128 if wide else 0)
        return start, self.h2 + wide, (self.d2 - wide if v < len(self.vols) - 1 else self.size - start)

    def _volume(self, v: int, lenient: bool = False):
        """Volume v's (ids, part size, volume size, start, data offset, data length), checked
        once against its own first part: what the headers predicted must be what it says.
        ``lenient``: a volume whose first part is lost is taken as predicted, with the sizes its
        second part names, so one lost article is not the whole volume."""
        if v in self.lay:
            return self.lay[v]
        ids, n = self.vols[v], len(self.vols)
        try:
            info, data = self._first(ids[0])
        except (ArticleMissing, Permanent):
            if not lenient or len(ids) < 2:
                raise
            info, _ = self._first(ids[1])
            p, vsize, (start, off, ln) = info["begin"] - 1, info["size"], self._span(v)
            if p < 1 or (len(ids) - 1) * p >= vsize or len(ids) * p < vsize or off + ln > vsize:
                raise CannotTell("rar volume differs from the prediction") from None
            return ids, p, vsize, start, off, ln  # not kept in `lay`: a strict read still says it is lost
        if v and not self.ordered and self._head(v)["vol"] not in (None, v):
            self._reorder()  # positions below v are already numbered right and do not move
            return self._volume(v)
        start, off, ln = self._span(v)
        if info["begin"] != 1 or not data:
            raise CannotTell("first part does not start the file")
        p, vsize = len(data), info["size"]
        if (len(ids) - 1) * p >= vsize or len(ids) * p < vsize:
            raise CannotTell("parts are not one size")
        if v:
            h = rar_head(data)
            h1 = self.head1
            if (h["vol"] not in (None, v) or h["name"] != h1["name"] or h["usize"] != self.size or
                    not h["before"] or h["after"] != (v < n - 1) or h["doff"] != off or
                    h["dsize"] != ln):
                raise CannotTell("rar volume differs from the prediction")
        if off + ln > vsize:
            raise CannotTell("rar data past the volume")
        self.lay[v] = (ids, p, vsize, start, off, ln)
        return self.lay[v]

    def _plan_rar(self, off: int, n: int, lenient: bool) -> list:
        """The parts of a RAR set's range: (id, begin, size, lo, hi, cached) with the slice of each
        part's bytes to keep."""
        plan = []
        for v in range(len(self.vols)):
            start, doff, ln = self._span(v)
            a, b = max(off, start), min(off + n, start + ln)
            if a >= b:
                continue
            ids, p, vsize, *_ = self._volume(v, lenient)
            q, e = doff + a - start, doff + b - start
            for k in range(q // p, (e - 1) // p + 1):
                mid = ids[k]
                plan.append((mid, k * p + 1, vsize, max(q - k * p, 0), min(e - k * p, p), self.first.get(mid)))
        return plan

    def read(self, off: int, n: int, lenient: bool = False) -> bytes:
        """``lenient``: an article no provider has whole (lost, or damaged where it is held) reads
        as zeros, so only that article's bytes are wrong, not the whole range. The caller checks
        the bytes (slice MD5, chunk digest): zeros are never taken for the file's."""
        with self._deadline():  # one deadline for all this call's waits for a link
            return self._read(off, n, lenient)

    def _gone_ok(self, mid: str):
        try:
            return self._part(mid)
        except (ArticleMissing, Permanent):  # damaged on every provider that has it is as gone as lost
            return None, None

    def _read(self, off: int, n: int, lenient: bool = False) -> bytes:
        try:
            with self.mu:  # the file's shared state; the articles are fetched after it is let go
                if self.failed:
                    raise CannotTell(self.failed)
                if self.ids is None and self.vols is None:
                    self._find()
                if off < 0 or n <= 0 or off + n > self.size:
                    raise CannotTell("range outside the file")
                if self.vols is not None:
                    plan = self._plan_rar(off, n, lenient)
                else:
                    p = self.part
                    plan = [(self.ids[k], k * p + 1, self.size, max(off - k * p, 0), min(off + n - k * p, p),
                             self.first.get(self.ids[k]))
                            for k in range(off // p, (off + n - 1) // p + 1)]
            need = [m for m, *_, c in plan if c is None]
            got = iter([self._gone_ok(m) for m in need] if lenient else self._parts(need))
            out = bytearray()
            for mid, begin, size, lo, hi, cached in plan:
                info, data = cached or next(got)
                if info is None:
                    out += bytes(hi - lo)
                    continue
                if info["begin"] != begin or info["size"] != size:
                    raise CannotTell("part out of place")
                out += data[lo:hi]
            if len(out) != n:
                raise CannotTell("range")
            return bytes(out) if lenient else Checked(out)
        except NntpUnavailable as e:
            # not remembered in `failed`: the hold in `down` keeps from knocking and ends by itself, so a
            # reader that lives as long as a promote answers again after a short outage
            raise ProviderDown(f"provider {e.kind}") from None
        except CannotTell as e:
            if self.ids is None and (self.vols is None or len(self.lay) < min(len(self.vols), 2)) \
                    and not isinstance(e, NoConnection):
                self._fail(str(e))  # no file to read: the same for every chunk
                raise CannotTell(str(e)) from None  # a probed part, not one of the range
            raise

    def par2_index(self) -> bytes:
        with self._deadline():  # one deadline for all this call's waits for a link
            return self._par2_index()

    def _par2_index(self) -> bytes:
        """The NZB's smallest .par2 file (its index: the recovery volumes are not needed),
        fetched and CRC-checked. CannotTell when the NZB names none, or it is too big."""
        with self.mu:
            try:
                cands = []
                for subj, ids in nzb_entries(self.nzb_bytes):  # largest first
                    q = re.search(r'"([^"]+)"', subj)
                    if q and q.group(1).lower().endswith(".par2"):
                        cands.append(ids)
                if not cands:
                    raise CannotTell("no par2")
                if len(cands[-1]) > PAR2_MAX_PARTS:
                    raise CannotTell("par2 too big")
                return b"".join(self._part(m)[1] for m in cands[-1])
            except NntpUnavailable as e:
                raise CannotTell(f"provider {e.kind}") from None

    def fetch_parts(self, ids: list[str], to_end: bool = False) -> bytes:
        """The decoded, CRC-checked bytes of a file of the NZB (a recovery volume), given its
        message-ids in part order. CannotTell as ``read`` does (ArticleMissing: a part no provider has).
        Permanent when they have to run `to_end`, the posted file's, and do not."""
        with self._deadline():
            with self.mu:
                try:
                    parts = self._parts(ids)
                    if to_end and parts[-1][0]["end"] != parts[-1][0]["size"]:
                        raise Permanent("the NZB leaves out the end of a file")
                    return b"".join(p[1] for p in parts)
                except NntpUnavailable as e:
                    raise CannotTell(f"provider {e.kind}") from None

    def plain_parts(self) -> int:
        with self._deadline():  # one deadline for all this call's waits for a link
            return self._plain_parts()

    def _plain_parts(self) -> int:
        """How many parts the file posted as itself has, once the NZB is seen to list every
        one of them (``_find``: its yEnc size is L's, the first part starts it and the count
        fits one part size). STAT only asks about the articles an NZB lists, so a PAR2 proof
        of a plain post needs this. CannotTell for a RAR set or anything else."""
        with self.mu:
            if self.failed:
                raise CannotTell(self.failed)
            try:
                if self.ids is None and self.vols is None:
                    self._find()
            except NntpUnavailable as e:
                self.vols = None  # a half-probed RAR set is not kept
                raise CannotTell(f"provider {e.kind}") from None
            except CannotTell as e:
                self.vols = None
                if not isinstance(e, NoConnection):
                    self._fail(str(e))  # as read(): no file to read
                raise
            if self.ids is None:
                raise Permanent("posted in rar volumes")
            return len(self.ids)

    def rar_volumes(self) -> list[tuple[int, int, bytes, bytes]]:
        with self._deadline():  # one deadline for all this call's waits for a link
            return self._rar_volumes()

    def _rar_volumes(self) -> list[tuple[int, int, bytes, bytes]]:
        """(start, length, head, tail) per volume of the stored RAR5 set that holds L: L's
        slice [start, start + length) sits between ``head`` (the volume's bytes before it)
        and ``tail`` (after it), both fetched and CRC-checked. The volume is exactly
        head + L's slice + tail when the upload is L. A part no provider has whole is zeros in
        them (the callers check every volume by its MD5s). CannotTell as ``read`` does."""
        with self.mu:
            try:
                if self.vols is None:
                    try:
                        self._find_rar(nzb_entries(self.nzb_bytes))
                    except CannotTell as e:
                        self.vols = None
                        if self.ids is None and not isinstance(e, NoConnection):
                            self._fail(str(e))  # as read(): no file to read (a plain post found is still read)
                        raise
                out = []
                for v in range(len(self.vols)):
                    start, off, ln = self._span(v)
                    ids, p, vsize, *_ = self._volume(v, lenient=True)
                    if vsize - off - ln > RAR_TAIL_MAX:
                        raise Permanent("rar volume holds more after the file")
                    head = ((self.first.get(ids[0]) or self._gone_ok(ids[0]))[1] or bytes(off))[:off]
                    for m in ids[:2]:
                        self.first.pop(m, None)  # not kept: a long set would hold every first part
                    k0, tail = (off + ln) // p, bytearray()
                    for k in range(k0, len(ids)):
                        info, data = self._gone_ok(ids[k])
                        if info is None:
                            data = bytes(min(p, vsize - k * p))
                        elif info["begin"] != k * p + 1 or info["size"] != vsize:
                            raise Permanent("part out of place")
                        tail += data
                    tail = bytes(tail[off + ln - k0 * p:])
                    if len(head) != off or len(tail) != vsize - off - ln:
                        raise Permanent("rar volume bytes")
                    out.append((start, ln, head, tail))
                return out
            except NntpUnavailable as e:
                raise CannotTell(f"provider {e.kind}") from None

    def close(self):
        self.closed = True  # a fetch still out gives its link up when it returns (_give)
        self._fail("closed", keep=True)  # a read still out (a straight read beside a re-read) opens no new link


class DirectReader:
    """ops.RemoteReader with no front end: ``read_range`` of a row's remote path is the posted file's
    bytes straight from the providers, so only what UsenetFile can prove (a plain post or a stored RAR
    set). ``nzbs``: {remote path: its NZB file}; ``read_nzb``: ops._read_restore_nzb; ``cfgs``: the
    providers. An article on none of them reads as zeros, as from the front end: the chunk list then
    says it is lost. Anything else raises CannotTell, which a promote counts as a read error."""

    def __init__(self, nzbs: dict, size: int, read_nzb, cfgs, conn_factory=_Conn):
        self.nzbs, self.size, self.read_nzb = nzbs, size, read_nzb
        self.cfgs, self.conn_factory = list(cfgs), conn_factory
        self.files: dict = {}
        self.mu = threading.Lock()

    def read_range(self, remote_path: str, offset: int, length: int) -> bytes:
        if length <= 0:
            return b""
        with self.mu:
            f = self.files.get(remote_path)
            if f is None:
                if not self.nzbs.get(remote_path) or not self.cfgs:
                    raise CannotTell("no NZB or no provider for this copy")
                try:
                    raw = self.read_nzb(self.nzbs[remote_path])
                except (OSError, EOFError):
                    raise CannotTell("NZB unreadable") from None
                f = self.files[remote_path] = UsenetFile(raw, self.cfgs[0], self.size, self.conn_factory,
                                                         alts=self.cfgs[1:])
        try:
            return f.read(offset, length)
        except ArticleMissing:
            return bytes(length)
        except ProviderDown:
            with self.mu:  # nobody watches a bulk restore: its next retry asks anew instead of waiting out DOWN_HOLD
                if all(t for t, _ in f.down) and self.files.get(remote_path) is f:
                    del self.files[remote_path]
            raise

    def close(self):
        with self.mu:
            for f in self.files.values():
                f.close()
