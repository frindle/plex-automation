"""A second, byte-identical source for an offloaded row: a "torrent twin".

An offloaded row keeps a local head and tail; the middle is read from usenet. When usenet loses
the release while someone watches, playback must not buffer. TorrentLeech (through the home
Jackett) carries many of our exact releases, so this module (1) finds a torrent whose file is
ours, proved by SHA-1 piece hashes of the held head/tail against the .torrent (metadata only,
nothing downloaded), (2) hands it to the home Deluge, pre-seeded with our held bytes so only the
rest downloads, (3) serves reads from the verified pieces of the partial file, and (4) says when
the tracker's seeding rule is met (no hit-and-runs, ever).

Everything with a side effect is injectable (HTTP get, Deluge client, clocks), and the module
touches nothing else in the package except state's kv and event log. Secrets (Jackett API key,
Deluge password) are read when needed and never logged or put in an exception text.
"""
import base64
import dataclasses
import errno
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from . import state as st

log = logging.getLogger("tiering.offload")

TORRENT_CFG_FILE = "/state/torrent.json"
MAX_FETCH = 10 * 1024 * 1024
OFFLOAD_IDS: set = set()  # rows a test request lets qualify treat as torrent-offload on; the live setting stays off
MIN_SEEDERS = 15  # a torrent that may be the only exact copy of an offloaded file
MAX_WHOLE_READS = 2  # whole-file reads of our file for one row in one qualify
PIECE_CAP = 64  # pieces verified per held range: bounds the reads of one candidate
GIB = 1024**3
_PIECE_DONE = 3  # Deluge's per-piece state for a finished piece


@dataclass(frozen=True)
class Cfg:
    jackett_url: str = "http://binhex-jackett:9117"
    jackett_config: str = "/mnt/user/appdata/binhex-jackett/Jackett/ServerConfig.json"
    deluge_host: str = "binhex-deluge"
    deluge_port: int = 58846
    deluge_auth: str = "/mnt/user/appdata/binhex-deluge/auth"
    deluge_user: str = "localclient"
    deluge_uid: int = 99  # the user and group binhex-deluge writes as (nobody:users on Unraid)
    deluge_gid: int = 100
    save_dir_deluge: str = "/data/Downloads/tiering"
    save_dir_local: str = "/mnt/user/data/Downloads/tiering"
    torrent_dir: str = "/state/torrents"
    seed_days: float = 21.0
    seed_ratio: float = 1.0
    seed_margin_s: float = 43200
    max_gb: float = 150.0
    search_gap_s: float = 30.0
    label: str = "tiering"
    min_verified: int = 4
    max_candidates: int = 3
    offload: bool = False  # a movie whose only exact copy is a torrent may be offloaded


def load_cfg(path=None) -> Cfg | None:
    """None (feature off) unless the file is readable JSON with "enabled": true."""
    path = path or os.environ.get("TIERING_TORRENT_FILE") or TORRENT_CFG_FILE
    try:
        with open(path, encoding="utf-8-sig") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or d.get("enabled") is not True:
        return None
    names = {f.name for f in dataclasses.fields(Cfg)}
    return Cfg(**{k: v for k, v in d.items() if k in names})


# --- bencode ---------------------------------------------------------------------------------

def _dec(raw, i, depth, spans=None):
    if depth > 64:
        raise ValueError("bencode nested too deep")
    c = raw[i:i + 1]
    if c == b"i":
        j = raw.index(b"e", i)
        return int(raw[i + 1:j]), j + 1
    if c == b"l":
        out, i = [], i + 1
        while raw[i:i + 1] != b"e":
            v, i = _dec(raw, i, depth + 1)
            out.append(v)
        return out, i + 1
    if c == b"d":
        out, i = {}, i + 1
        while raw[i:i + 1] != b"e":
            k, i = _dec(raw, i, depth + 1)
            if not isinstance(k, bytes):
                raise ValueError("bencode key is not a string")
            s = i
            out[k], i = _dec(raw, i, depth + 1)
            if spans is not None:
                spans[k] = (s, i)
        return out, i + 1
    if c.isdigit():
        j = raw.index(b":", i)
        n = int(raw[i:j])
        if j + 1 + n > len(raw):
            raise ValueError("bencode string runs past the end")
        return raw[j + 1:j + 1 + n], j + 1 + n
    raise ValueError("bad bencode")


def _decode(raw, spans=None):
    try:
        obj, end = _dec(raw, 0, 0, spans)
    except (ValueError, IndexError) as e:
        raise ValueError(f"malformed bencode: {e}") from None
    if end != len(raw):
        raise ValueError("trailing bytes after bencode")
    return obj


def bdecode(raw: bytes):
    return _decode(raw)


@dataclass(frozen=True)
class TFile:
    path: tuple
    length: int
    offset: int


@dataclass(frozen=True)
class Meta:
    name: str
    piece_length: int
    pieces: bytes
    files: list
    total: int
    info_hash: str
    single: bool
    v2: bool = False  # v2 or hybrid: its layout is not what this parser reads


def _part(b):
    s = b.decode("utf-8", "replace")
    if s in ("", ".", "..") or "/" in s or "\\" in s or "\0" in s:
        raise ValueError("unsafe path component")  # the path is created on disk later
    return s


def parse_torrent(raw: bytes) -> Meta:
    spans = {}
    top = _decode(raw, spans)
    try:
        if not isinstance(top, dict) or not isinstance(top[b"info"], dict):
            raise ValueError("no info dict")
        info = top[b"info"]
        s, e = spans[b"info"]
        name = _part(info[b"name"])
        pl, pieces = info[b"piece length"], info[b"pieces"]
        if not isinstance(pl, int) or pl <= 0 or not isinstance(pieces, bytes) or len(pieces) % 20:
            raise ValueError("bad pieces")
        single = b"files" not in info
        if single:
            files, off = [TFile((name,), info[b"length"], 0)], info[b"length"]
        else:
            files, off = [], 0
            for f in info[b"files"]:
                parts = tuple(_part(p) for p in f[b"path"])
                if not parts or not isinstance(f[b"length"], int) or f[b"length"] < 0:
                    raise ValueError("bad file entry")
                files.append(TFile(parts, f[b"length"], off))
                off += f[b"length"]
        if not isinstance(off, int) or off <= 0 or len(pieces) // 20 != math.ceil(off / pl):
            raise ValueError("piece count does not match the size")
    except (KeyError, TypeError, AttributeError) as ex:
        raise ValueError(f"malformed torrent: {type(ex).__name__} {ex}") from None
    return Meta(name, pl, pieces, files, off, hashlib.sha1(raw[s:e]).hexdigest(), single,
                b"meta version" in info or b"file tree" in info)


# --- Jackett ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Result:
    title: str
    size: int
    link: str
    seeders: int | None  # None: the indexer gave no count, which is not 0
    indexer: str
    info_hash: str = ""


_search_lock = threading.Lock()
_last_search = -1e18
_clock = time.monotonic
_sleep = time.sleep


def _default_get(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": "tiering"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(MAX_FETCH + 1)
    if len(data) > MAX_FETCH:
        raise ValueError("response too large")
    return data


def _api_key(cfg):
    with open(cfg.jackett_config, encoding="utf-8-sig") as f:
        return json.load(f)["APIKey"]


class Refused(OSError):
    """The server's answer is no: asking again gives the same."""


def _fetch(get, url):
    try:
        return (get or _default_get)(url, 30)
    except Exception as e:  # the url holds the API key: say only what failed
        code = getattr(e, "code", 0) or 0
        # 3xx is a magnet link: urllib follows every other redirect
        kind = Refused if 300 <= code < 500 and code not in (408, 429) else OSError
        raise kind(f"jackett request failed: {type(e).__name__} {code or ''}") from None


def search(cfg, query, *, get=None) -> list:
    global _last_search
    qs = urllib.parse.urlencode({"apikey": _api_key(cfg), "t": "search", "q": query})
    url = f"{cfg.jackett_url}/api/v2.0/indexers/all/results/torznab/api?{qs}"
    with _search_lock:
        wait = _last_search + cfg.search_gap_s - _clock()
        if wait > 0:
            _sleep(wait)
        _last_search = _clock()
        body = _fetch(get, url)
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise OSError("jackett answered with invalid XML") from None
    out = []
    for it in root.iter("item"):
        attrs = {a.get("name"): a.get("value") for a in it if a.tag.endswith("}attr")}
        try:
            size = int(it.findtext("size") or attrs.get("size") or 0)
            seeders = int(attrs["seeders"]) if attrs.get("seeders") else None
        except ValueError:
            continue
        link = it.findtext("link")
        if link:
            out.append(Result(it.findtext("title") or "", size, link, seeders,
                              it.findtext("jackettindexer") or "", (attrs.get("infohash") or "").lower()))
    return out


def fetch_torrent(cfg, link, *, get=None) -> bytes:
    if link.startswith("magnet:"):
        raise Refused("a magnet link")
    data = _fetch(get, link)
    if len(data) > MAX_FETCH:
        raise ValueError("torrent too large")
    return data


# --- matching --------------------------------------------------------------------------------

def _norm(s):
    return " ".join(re.split(r"[.\s_]+", s.lower())).strip()


def _title_year(name):
    m = re.match(r"^(.*?)[\s.\-_(\[]+((?:19|20)\d\d)(?![0-9])", name)
    if not m or not m.group(1).strip(" .-_"):
        return None
    return f"{_norm(m.group(1))} {m.group(2)}"


def _verified(meta, f, read_local, have):
    """(verified, mismatched) piece counts of file `f` against what we hold."""
    pl, ok, bad = meta.piece_length, 0, 0
    for lo, hi in have:
        lo, hi = max(lo, 0), min(hi, f.length)
        i, n = -(-(f.offset + lo) // pl), 0
        while n < PIECE_CAP and i < len(meta.pieces) // 20:
            s = i * pl
            e = min(s + pl, meta.total)
            if e > f.offset + hi:
                break
            data = read_local(s - f.offset, e - s)
            if len(data) != e - s:
                raise OSError("short local read")
            if hashlib.sha1(data).digest() == meta.pieces[i * 20:i * 20 + 20]:
                ok += 1
            else:
                bad += 1
            i, n = i + 1, n + 1
    return ok, bad


def _candidates(cfg, row, search_fn):
    size, name = row["size"], row["release_name"]
    cap = cfg.max_gb * GIB
    res = [r for r in search_fn(cfg, name) if r.size <= cap]
    exact = [r for r in res if _norm(r.title) == _norm(name)]
    if not exact:
        q = _title_year(name)
        hi = min(size * 1.5, cap)
        exact = [r for r in (search_fn(cfg, q) if q else []) if size <= r.size <= hi]
    return sorted(exact, key=lambda r: (_norm(r.title) != _norm(name), -(r.seeders or 0)))


_VIDEO = re.compile(r"\.(?:mkv|mp4|avi|m4v|ts|m2ts)$", re.I)


def kept_names(directory) -> dict:
    """{size of a video file: release names of the kept .torrent files that hold one that long}. Only the name and the
    file lengths of each are read: no tracker, link or data is looked at, kept or logged."""
    out: dict = {}
    try:
        files = sorted(f for f in os.listdir(directory) if f.endswith(".torrent"))
    except OSError:
        return out
    for fn in files:
        try:
            with open(os.path.join(directory, fn), "rb") as f:
                raw = f.read(MAX_FETCH + 1)
            meta = parse_torrent(raw) if len(raw) <= MAX_FETCH else None
        except Exception:  # noqa: BLE001  # one unreadable file: the others still give names
            continue
        if meta is None or meta.v2:
            continue
        name = _VIDEO.sub("", meta.name)
        for t in meta.files:
            if _VIDEO.search(t.path[-1]) and name not in out.setdefault(t.length, []):
                out[t.length].append(name)
    return out


def find_twin(cfg, row, read_local, have, *, search=None, fetch=None):
    """The row's verified twin, or None when the search shows none. A search that could not be
    asked raises OSError: that is not "there is none"."""
    search_fn, fetch_fn = search or globals()["search"], fetch or fetch_torrent
    cands = _candidates(cfg, row, search_fn)[:cfg.max_candidates]
    for r in cands:
        try:
            raw = fetch_fn(cfg, r.link)
            meta = parse_torrent(raw)
            for idx, f in enumerate(meta.files):
                if f.length != row["size"]:
                    continue
                ok, bad = _verified(meta, f, read_local, have)
                if bad == 0 and ok >= cfg.min_verified:
                    return _accept(cfg, row, r, raw, meta, idx, ok)
        except (OSError, ValueError) as e:
            log.info("torrent twin %s: candidate %r skipped (%s)", row["id"], r.title, e)
    log.info("torrent twin %s: none of %d candidates verified", row["id"], len(cands))
    return None


class Stop(Exception):
    """The whole-file read was told to stop: no verdict."""


def _read_n(src, n):
    data = src.read(n)
    if len(data) != n:
        raise OSError("short local read")
    return data


def _whole(meta, f, path, stop):
    """Read the file once; every piece wholly inside it is hashed. (sha256, pieces, lead, trail),
    or None when a piece is wrong. A piece shared with a neighbour file is not checked: lead and
    trail are the bytes of the file before the first and after the last piece it owns."""
    pl, end = meta.piece_length, f.offset + f.length
    first = -(-f.offset // pl)
    last = end // pl if end < meta.total else len(meta.pieces) // 20  # the short last piece is wholly ours
    lead = min(first * pl - f.offset, f.length)
    trail = end - min(last * pl, meta.total) if last > first else f.length - lead
    cmd = (["ionice", "-c", "3"] if shutil.which("ionice") else []) + ["cat", "--", path]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)  # idle disk class: Plex and the arrs come first
    sha, ok = hashlib.sha256(), 0
    try:
        sha.update(_read_n(proc.stdout, lead))
        for i in range(first, last):
            if stop and stop():
                raise Stop()
            data = _read_n(proc.stdout, min((i + 1) * pl, meta.total) - i * pl)
            sha.update(data)
            if hashlib.sha1(data).digest() != meta.pieces[i * 20:i * 20 + 20]:
                return None
            ok += 1
        sha.update(_read_n(proc.stdout, trail))
        if proc.stdout.read(1):
            raise OSError("local file longer than the torrent's")
    finally:
        proc.kill()
        proc.wait()
    return sha.hexdigest(), ok, lead, trail


def find_whole(cfg, row, path, take, *, stop=None, search=None, fetch=None):
    """The twin of a file that has no Usenet copy, or None. Every piece wholly inside the file is
    hashed in one read (a wrong piece or a read error: the candidate is not usable) and the sha256
    comes from that same read. OSError: the search could not be asked, or the read budget is spent."""
    search_fn, fetch_fn = search or globals()["search"], fetch or fetch_torrent
    cands = [r for r in _candidates(cfg, row, search_fn) if (r.seeders or 0) >= MIN_SEEDERS]
    reads, unasked = 0, None
    for r in cands[:cfg.max_candidates]:
        try:
            raw = fetch_fn(cfg, r.link)
            meta = parse_torrent(raw)
        except (ValueError, Refused) as e:
            log.info("torrent whole %s: candidate %r skipped (%s)", row["id"], r.title, e)
            continue
        except OSError as e:  # a question not asked, not a wrong candidate: the others are still looked at
            unasked = e
            continue
        for idx, f in enumerate(meta.files):
            if f.length != row["size"] or meta.v2:
                continue
            if reads == MAX_WHOLE_READS:
                return None
            if not take():  # one slot per read; a candidate that is not read takes none
                raise OSError("whole-file read budget spent")
            reads += 1
            try:
                got = _whole(meta, f, path, stop)
            except OSError as e:
                log.info("torrent whole %s: candidate %r skipped (%s)", row["id"], r.title, e)
                break
            if got and got[1] >= cfg.min_verified:
                twin = _accept(cfg, row, r, raw, meta, idx, got[1])
                return {**twin, "sha256": got[0], "lead": got[2], "trail": got[3]}
    if unasked:
        raise unasked
    return None


def _accept(cfg, row, r, raw, meta, idx, ok):
    os.makedirs(cfg.torrent_dir, exist_ok=True)
    path = os.path.join(cfg.torrent_dir, f"{meta.info_hash}.torrent")
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(raw)
    os.replace(tmp, path)
    f = meta.files[idx]
    log.info("torrent twin %s: %r verified %d pieces (%s)", row["id"], r.title, ok, meta.info_hash)
    return {"info_hash": meta.info_hash, "name": meta.name, "file_index": idx,
            "file_offset": f.offset, "file_path": list(f.path), "file_length": f.length,
            "piece_length": meta.piece_length, "num_pieces": len(meta.pieces) // 20,
            "total": meta.total, "title": r.title, "indexer": r.indexer, "seeders": r.seeders, "listed_size": r.size,
            "verified": ok, "torrent_file": path, "multi": not meta.single}


# --- Deluge ----------------------------------------------------------------------------------

STATUS_KEYS = ["pieces", "progress", "state", "save_path", "ratio", "seeding_time"]


def _client_factory(cfg):
    from deluge_client import DelugeRPCClient  # lazy: tests and the test image lack it
    pw = None
    with open(cfg.deluge_auth, encoding="utf-8") as f:
        for line in f:
            p = line.strip().split(":")
            if len(p) >= 2 and p[0] == cfg.deluge_user:
                pw = p[1]
    if pw is None:
        raise OSError("deluge user not in the auth file")
    return DelugeRPCClient(cfg.deluge_host, cfg.deluge_port, cfg.deluge_user, pw,
                           decode_utf8=True, automatic_reconnect=False, timeout=10)


DOWN_S = 30.0  # a Deluge that failed to answer is not asked again for this long


def _broken(e):
    return isinstance(e, OSError) or type(e).__name__ in ("ConnectionLostException", "BadLoginError")


class Deluge:
    def __init__(self, cfg, client_factory=None):
        self.cfg = cfg
        self._factory = client_factory or _client_factory
        self._c = None
        self._lock = threading.Lock()  # one socket, used by the fill's threads and the hook's
        self._down_until = 0.0

    def _call(self, method, *args, wait=True):
        """wait=False (the fill's loop): give up after a second when another call holds the socket.
        A Deluge that just failed to answer is not asked again for DOWN_S, so a fill that asks it
        every pass does not wait out a connect timeout each time."""
        if time.monotonic() < self._down_until:
            raise OSError("deluge did not answer a moment ago")
        if not self._lock.acquire(timeout=-1 if wait else 1.0):
            raise OSError("deluge busy")
        try:
            for attempt in (0, 1):
                try:
                    if self._c is None:
                        self._c = self._factory(self.cfg)
                        self._c.connect()
                    return self._c.call(method, *args)
                except Exception as e:
                    if attempt or not _broken(e):
                        if _broken(e):
                            self._down_until = time.monotonic() + DOWN_S
                        raise
                    self._c = None  # reconnect once
        finally:
            self._lock.release()

    def add(self, raw, opts=None):
        """The torrent's id, or None when Deluge already had it: that one is somebody else's (the
        owner's own download, another row's pack) and is left exactly as it is, label included."""
        cfg = self.cfg
        tid = parse_torrent(raw).info_hash
        options = {"download_location": cfg.save_dir_deluge, "move_completed": False,
                   "sequential_download": True, "auto_managed": False, "stop_at_ratio": False,
                   "remove_at_ratio": False, "add_paused": False, "pre_allocate_storage": False}
        options.update(opts or {})
        try:
            got = self._call("core.add_torrent_file", tid + ".torrent",
                             base64.b64encode(raw).decode(), options)
        except Exception as e:
            if "already" not in str(e).lower():
                raise
            got = None
        if not got:
            return None
        tid = got
        try:
            try:
                self._call("label.add", cfg.label)
            except Exception as e:
                if "exist" not in str(e).lower():
                    raise
            self._call("label.set_torrent", tid, cfg.label)
        except Exception as e:
            log.warning("torrent label failed: %s", type(e).__name__)
        return tid

    def status(self, tid, keys, wait=True) -> dict:
        return self._call("core.get_torrent_status", tid, keys, wait=wait) or {}

    def remove(self, tid, remove_data) -> bool:
        return bool(self._call("core.remove_torrent", tid, remove_data))

    def torrents(self, keys=None) -> dict:
        return self._call("core.get_torrents_status", {"label": self.cfg.label},
                          keys or STATUS_KEYS) or {}


ARR_LABELS = {"radarr", "sonarr", "radarr-upgrade", "radarr-upgrade-recent", "sonarr-upgrade", "sonarr-upgrade-recent"}
LIBRARY_ROOT = "/data/Media"  # Deluge's name for the library: a torrent saved there seeds from the library itself


def disk_candidates(path, gate_pairs):
    """Every disk path a path in Deluge's namespace can have. The pairs name the library only ('/mnt/disk1/data/Media' for
    '/data/Media'); the other shares lie beside it on the same disk, so the common tail of a pair is cut ('/mnt/disk1'
    for '') and every disk is a candidate."""
    out = []
    for disk, deluge in gate_pairs:
        dc, vc = disk.strip("/").split("/"), deluge.strip("/").split("/")
        k = 0
        while k < min(len(dc), len(vc)) and dc[-1 - k] == vc[-1 - k]:
            k += 1
        droot, vroot = "".join("/" + x for x in dc[:len(dc) - k]), "".join("/" + x for x in vc[:len(vc) - k])
        if path == vroot or path.startswith(vroot + "/"):
            c = droot + path[len(vroot):]
            if c not in out:
                out.append(c)
    return out


def disk_of(path, gate_pairs, exists=os.path.lexists):
    """The disk path of a path in Deluge's namespace: the first disk that has it, else None."""
    return next((c for c in disk_candidates(path, gate_pairs) if exists(c)), None)


def torrent_of_file(path, torrents, gate_pairs):
    """(hash, seeding_time, label) of the one torrent that has this very file (none or several: None). `torrents` is Deluge's
    core.get_torrents_status with label, save_path, seeding_time and files. A file of the same size is a candidate;
    only the same inode (st_dev, st_ino) decides. A torrent saved in the library is never one."""
    try:
        s = os.stat(path)
    except OSError:
        return None
    found = []
    for h, t in (torrents or {}).items():
        sp = str(t.get("save_path") or "")
        if sp == LIBRARY_ROOT or sp.startswith(LIBRARY_ROOT + "/"):
            continue
        for f in t.get("files") or []:
            if f.get("size") != s.st_size:
                continue
            d = disk_of(os.path.join(sp, str(f.get("path") or "")), gate_pairs)
            try:
                x = os.stat(d) if d else None
            except OSError:
                x = None
            if x and (x.st_dev, x.st_ino) == (s.st_dev, s.st_ino):
                found.append((h, t.get("seeding_time") or 0, t.get("label") or ""))
                break
    return found[0] if len(found) == 1 else None


# --- seeding the held bytes, reading the rest ------------------------------------------------

def _local_path(cfg, twin, base=None):
    p = [base or cfg.save_dir_local, twin["name"]]
    if twin.get("multi", twin["file_path"] != [twin["name"]]):
        return os.path.join(*p, *twin["file_path"])
    return os.path.join(*p)


def seed_file(cfg, twin, read_local, have) -> str:
    """Put our held bytes where Deluge will look, so its hash check marks those pieces done.
    A file already there is never overwritten: only all-zero stretches are filled."""
    path = _local_path(cfg, twin)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    length = twin["file_length"]
    if not os.path.exists(path):
        open(path, "wb").close()
    with open(path, "r+b") as f:
        if os.fstat(f.fileno()).st_size < length:
            f.truncate(length)
        for lo, hi in have:
            hi = min(hi, length)
            for o in range(max(lo, 0), hi, 8 << 20):
                n = min(8 << 20, hi - o)
                f.seek(o)
                if f.read(n).strip(b"\0"):
                    continue
                f.seek(o)
                f.write(read_local(o, n))
    _hand_to_deluge(cfg, path)
    return path


def _hand_to_deluge(cfg, path):
    """Deluge must write the pieces it downloads into the file and folders made here: a write it is
    refused puts the torrent in libtorrent's upload mode, which drops every seed for good (smoke 2205,
    12-19: root-owned 644 file, 0 seeds of 23 for 17 min)."""
    if os.geteuid() != 0:
        return  # shortcut: only a root runner can hand them over; any other must run as Deluge's user
    top = os.path.abspath(cfg.save_dir_local)
    p = os.path.abspath(path)
    while True:
        os.chown(p, cfg.deluge_uid, cfg.deluge_gid)
        if p == top or len(p) <= len(top):
            break
        p = os.path.dirname(p)


class NotYet(OSError):
    """The pieces for this read are not on disk yet (or Deluge cannot say)."""

    not_yet = True  # ops detects it by this attribute (no import of this module)

    def __init__(self, msg="torrent pieces not ready"):
        super().__init__(errno.EAGAIN, msg)


def remote_path(info_hash) -> str:
    return f"torrent:{info_hash}"


def parse_remote(path):
    return path[8:] if path.startswith("torrent:") else None


class TorrentReader:
    """RemoteReader over the partial download: only ever reads finished pieces, never blocks."""

    def __init__(self, deluge, cfg, twins, clock=time.monotonic):
        self.deluge, self.cfg, self.twins, self._clock = deluge, cfg, twins, clock
        self._cache = {}

    def _status(self, ih):
        t = self._clock()
        hit = self._cache.get(ih)
        if hit and t - hit[0] <= 1.0:
            return hit[1]
        try:
            s = self.deluge.status(ih, ["pieces", "progress", "state", "save_path", "download_payload_rate"],
                                   wait=False)
        except Exception as e:
            raise NotYet(f"deluge unavailable: {type(e).__name__}") from None
        self._cache[ih] = (t, s)
        return s

    def read_range(self, remote, off, n) -> bytes:
        ih = parse_remote(remote)
        tw = self.twins.get(ih)
        if tw is None:
            raise NotYet("unknown torrent")
        if n <= 0:
            return b""
        s = self._status(ih)
        if not s:
            raise NotYet("not in the session")
        pieces, pl = s.get("pieces"), tw["piece_length"]
        done = s.get("progress", 0) >= 100 or s.get("state") == "Seeding"
        a = tw["file_offset"] + off
        if pieces is None:
            if not done:
                raise NotYet()
        elif not all(i < len(pieces) and pieces[i] == _PIECE_DONE
                     for i in range(a // pl, (a + n - 1) // pl + 1)):
            raise NotYet()
        sp, dd = s.get("save_path") or self.cfg.save_dir_deluge, self.cfg.save_dir_deluge
        inside = sp == dd or sp.startswith(dd.rstrip("/") + "/")
        base = self.cfg.save_dir_local + sp[len(dd):] if inside else sp
        # the pieces are done, so the bytes are on disk: a file that cannot give them is not where this
        # container sees Deluge's downloads, and waiting will not change that (a plain error drops the torrent)
        with open(_local_path(self.cfg, tw, base), "rb") as f:
            f.seek(off)
            data = f.read(n)
        if len(data) != n:
            raise OSError(f"short read of a finished piece: {len(data)} of {n} bytes")
        return data


# --- per-row state ---------------------------------------------------------------------------

def twin_of(db, row_id):
    return st.kv_get(db, f"torrent:twin:{row_id}")


def set_twin(db, row_id, twin) -> None:
    st.kv_set(db, f"torrent:twin:{row_id}", twin)


def mark_no_twin(db, row_id) -> None:
    st.kv_set(db, f"torrent:none:{row_id}", time.time())


def search_due(db, row_id, now, again_s=7 * 86400) -> bool:
    ts = st.kv_get(db, f"torrent:none:{row_id}")
    return ts is None or now - ts >= again_s


def ensure_started(db, cfg, row_id, twin, deluge, read_local, have) -> bool:
    try:
        key = f"torrent:started:{row_id}"
        if deluge.status(twin["info_hash"], ["state"]):
            # started for this row before, or never by this row (the owner's own torrent, another
            # row's file of one pack): read from it; without a started key the janitor never removes it
            return True
        if str((st.get(db, row_id) or {}).get("remote_path") or "").startswith("/torrent/"):
            # the torrent is this row's only exact copy: it needs the whole torrent and the rest of the fill
            need = twin["total"] + max(0, twin["file_length"] - sum(hi - lo for lo, hi in have))
            if shutil.disk_usage(cfg.save_dir_local).free < need:
                log.warning("torrent start for %s: not enough free space (%d bytes needed)", row_id, need)
                return False
        seed_file(cfg, twin, read_local, have)
        with open(twin["torrent_file"], "rb") as f:
            raw = f.read()
        if not deluge.add(raw):
            return True  # it came into Deluge meanwhile: not ours either
        d = {"info_hash": twin["info_hash"], "ts": time.time()}
        st.kv_set(db, key, d)
        st.log_event(db, row_id, "torrent_started", d)
        return True
    except Exception as e:
        log.warning("torrent start for %s failed: %s: %s", row_id, type(e).__name__, e)
        return False


def seed_done(status, cfg) -> bool:
    """Hit-and-run safety: complete AND the ratio or the seeding time of the tracker's rule met."""
    try:
        if status["progress"] < 100:
            return False
        return (status.get("ratio", -1) >= cfg.seed_ratio
                or status.get("seeding_time", -1) >= cfg.seed_days * 86400 + cfg.seed_margin_s)
    except (KeyError, TypeError):
        return False


# --- the promote's side (ops._fill_middle `torrent`, runner) ---------------------------------

STALL_S = 300.0  # downloading with no new piece this long: the torrent is not counted on


class Hook:
    """One row's torrent copy for ops._fill_middle: `path`, `start(have, stub)`, `alive()`,
    `eta(off, n)`, `starting()`. start() returns at once; the seeding and the add run in a thread."""

    def __init__(self, cfg, db_path, row_id, twin, deluge=None, clock=time.monotonic):
        self.cfg, self.db_path, self.row_id, self.twin = cfg, db_path, row_id, twin
        self.deluge = deluge or Deluge(cfg)
        self.path = remote_path(twin["info_hash"])
        self.tr = TorrentReader(self.deluge, cfg, {twin["info_hash"]: twin}, clock)
        self._clock = clock
        self._ok = None  # None: not started or starting; then what ensure_started said
        self._seen = (-1, clock())  # (pieces done, when that count was first seen)
        self.thread = None

    def start(self, have, stub):
        def run():
            try:
                db = st.open_existing_db(self.db_path)
                try:
                    with open(stub, "rb") as f:
                        self._ok = ensure_started(db, self.cfg, self.row_id, self.twin, self.deluge,
                                                  lambda o, n: os.pread(f.fileno(), n, o), have)
                finally:
                    db.close()
            except Exception as e:  # noqa: BLE001
                log.warning("torrent start for %s failed: %s: %s", self.row_id, type(e).__name__, e)
                self._ok = False
            self._seen = (-1, self._clock())  # the stall clock starts after the hash check

        self.thread = threading.Thread(target=run, daemon=True, name=f"torrent-{self.row_id}")
        self.thread.start()

    def _status(self):
        try:
            return self.tr._status(self.twin["info_hash"]) or {}
        except NotYet:
            return {}

    def starting(self) -> bool:
        """start() was asked and has not finished: Deluge may not answer the fill yet."""
        return self.thread is not None and self._ok is None

    def alive(self) -> bool:
        if self._ok is False:
            return False
        if self._ok is None:
            return True  # still starting: our bytes going in, Deluge's hash check
        s = self._status()
        if s.get("state") == "Error":
            return False
        if s.get("progress", 0) >= 100 or s.get("state") == "Seeding":
            return True  # every piece is in: its reads answer at once
        # downloading, paused, queued, gone from the session or Deluge not answering: no new piece
        # for STALL_S and the torrent is not counted on
        got = sum(1 for p in (s.get("pieces") or ()) if p == _PIECE_DONE) if s else -1
        t = self._clock()
        if got != self._seen[0]:
            self._seen = (got, t)
        elif t - self._seen[1] > STALL_S:
            return False
        return True

    def eta(self, off, n):
        """Seconds until the pieces of [off, off+n) of the file are in, or None (cannot tell)."""
        s = self._status()
        if not s:
            return None
        pieces, pl = s.get("pieces"), self.twin["piece_length"]
        if pieces is None:
            return 0.0 if (s.get("progress", 0) >= 100 or s.get("state") == "Seeding") else None
        last = (self.twin["file_offset"] + off + max(n, 1) - 1) // pl
        missing = sum(1 for p in pieces[:last + 1] if p != _PIECE_DONE)  # sequential: all before it come first
        if not missing:
            return 0.0
        rate = s.get("download_payload_rate") or 0
        if s.get("state") != "Downloading" or rate <= 0:
            return None
        return missing * pl / rate


class Dispatch:
    """A promote reader that reads torrent:<info hash> paths from the torrent and the rest as before."""

    def __init__(self, inner, tr):
        self.inner, self.tr = inner, tr

    def read_range(self, remote, off, n):
        if parse_remote(remote) is not None:
            return self.tr.read_range(remote, off, n)
        return self.inner.read_range(remote, off, n)

    def read_articles(self, remote, off, n):
        if parse_remote(remote) is not None:
            return None
        fn = getattr(self.inner, "read_articles", None)
        return fn(remote, off, n) if fn else None

    def __getattr__(self, k):
        return getattr(self.inner, k)


def hook_for(db, db_path, row, cfg=None):
    """The row's Hook when the feature is on and a verified twin is on record, else None."""
    cfg = cfg or load_cfg()
    if cfg is None:
        return None
    twin = twin_of(db, row["id"])
    if not twin or not os.path.exists(twin.get("torrent_file") or ""):
        return None
    return Hook(cfg, db_path, row["id"], twin)


# --- the twin scan and the seed janitor (python -m tiering.offload.torrent scan|janitor) ------

def _held(row):
    return [(0, row["head_len"]), (row["size"] - row["tail_len"], row["size"])]


def scan(db, cfg, ids=None, limit=10, now=None, **kw) -> dict:
    """Look for a verified torrent twin of offloaded rows that have none on record. Without ids a
    row is asked at most once a week; metadata only, nothing is downloaded."""
    now = time.time() if now is None else now
    rows = [st.get(db, i) for i in ids] if ids else st.list_files(db, "offloaded")
    out, unasked = {}, []
    for row in rows:
        if len(out) + len(unasked) >= limit:
            break
        if not row or row.get("state") != "offloaded" or not row.get("release_name") or not row.get("stub_path"):
            continue
        if twin_of(db, row["id"]) or (not ids and not search_due(db, row["id"], now)):
            continue
        try:
            with open(row["stub_path"], "rb") as f:
                fd = f.fileno()
                try:
                    twin = find_twin(cfg, row, lambda o, n: os.pread(fd, n, o), _held(row), **kw)
                except OSError as e:
                    log.info("torrent twin %s: search failed (%s)", row["id"], e)
                    unasked.append(row["id"])
                    continue
        except OSError as e:
            log.info("torrent twin %s: stub not readable (%s)", row["id"], type(e).__name__)
            continue
        if twin:
            set_twin(db, row["id"], twin)
            st.log_event(db, row["id"], "torrent_twin", {k: twin[k] for k in ("info_hash", "title", "verified")})
        else:
            mark_no_twin(db, row["id"])
        out[row["id"]] = twin["title"] if twin else None
    if out:
        # the search answered for other rows, so these failed on their own: not asked again at every
        # run. When it answered for none (it is down), nothing is stored and the next run asks again.
        for i in unasked:
            mark_no_twin(db, i)
    return out


SEEDERS_MIN = 10  # fewer than this and the movie is brought back whole
SEEDERS_DAY_S = 86400.0
SEEDERS_EVERY_S = 20 * 3600.0  # due again after 20 h: a few failed runs still leave every row an answer a day
SEEDERS_ALERT_S = 3 * 86400.0


def check_seeders(db, cfg, now=None, *, get=None) -> dict:
    """The daily seeder count of rows whose only exact copy is a torrent (no NZB, a /torrent/ remote
    path). A row is asked about once its last answer is a day old, oldest try first, a day's worth
    spread over the hourly runs. Only the same torrent counts (its info hash, or without one the
    same title, indexer and size). No answer (search failed, torrent not listed, no count) keeps the
    last one and asks again later; 3 days without any raise one alert. Under SEEDERS_MIN: a
    weekly_flag event, one row at a time. Nothing is removed. Returns {row id: seeders}."""
    now = time.time() if now is None else now  # not behind cfg.offload: a test request offloads such rows with it off
    only = lambda r: not r.get("nzb_path") and (r.get("remote_path") or "").startswith("/torrent/")  # noqa: E731
    offl, prom = st.list_files(db, "offloaded"), st.list_files(db, "promoting")
    for k in st.kv_list(db, "torrent:seeders:"):  # a row that is whole again starts fresh when offloaded again
        if k not in {str(r["id"]) for r in offl + prom}:
            st.kv_del(db, f"torrent:seeders:{k}")
    rows = [r for r in offl if only(r) and twin_of(db, r["id"])]
    seen = {r["id"]: st.kv_get(db, f"torrent:seeders:{r['id']}") or {"since": now} for r in rows}
    save = lambda r: st.kv_set(db, f"torrent:seeders:{r['id']}", seen[r["id"]])  # noqa: E731
    queued = set(st.kv_get(db, "flagged", [])) | {str(e["id"]) for e in st.events(
        db, after_seq=st.kv_get(db, "weekly_flag_cursor", 0)) if e["kind"] == "weekly_flag"}
    busy = any(only(r) for r in prom) or any(str(r["id"]) in queued for r in rows)
    due = sorted((r for r in rows if now - seen[r["id"]].get("ok_ts", 0) >= SEEDERS_EVERY_S),
                 key=lambda r: seen[r["id"]].get("tried_ts", 0))
    out = {}
    for r in due[:-(-len(rows) // 15) + 1]:  # all of them in 15 hourly runs: room for the searches a failed run loses
        d, twin = seen[r["id"]], twin_of(db, r["id"])
        d["tried_ts"] = now - SEEDERS_DAY_S / 2  # a failed search stays ahead of the rows asked today
        try:
            hits = [x for x in search(cfg, twin.get("title") or r["release_name"], get=get)
                    if (x.info_hash == twin["info_hash"].lower() if x.info_hash else
                        (x.title, x.indexer, x.size) == (twin.get("title"), twin.get("indexer"), twin.get("listed_size")))]
        except OSError as e:
            log.info("torrent seeders %s: search failed (%s)", r["id"], e)
            save(r)
            break  # the indexer is down: the next run asks again
        d["tried_ts"] = now
        known = [x.seeders for x in hits if x.seeders is not None]
        if known:
            d.update(seeders=max(known), ok_ts=now, alerted=False)
            out[r["id"]] = d["seeders"]
        save(r)
    low = [(seen[r["id"]]["seeders"], r) for r in rows if seen[r["id"]].get("seeders", SEEDERS_MIN) < SEEDERS_MIN]
    if low and not busy:  # decided from the stored counts, so a row found low while another was busy is next
        st.log_event(db, min(low, key=lambda x: x[0])[1]["id"], "weekly_flag", {"reasons": ["torrent seeders"]})
    quiet = {i: now - (d.get("ok_ts") or d["since"]) for i, d in ((r["id"], seen[r["id"]]) for r in rows)}
    if any(t >= SEEDERS_ALERT_S and not seen[i].get("alerted") for i, t in quiet.items()):
        # an outage silences the rows over one day: those a day behind the first belong to the same alert
        spell = [i for i, t in quiet.items() if t >= SEEDERS_ALERT_S - SEEDERS_DAY_S]
        st.log_event(db, max(spell, key=quiet.get), "torrent_seeders_unknown",
                     {"days": SEEDERS_ALERT_S // 86400, "rows": len(spell)})
        for i in spell:
            seen[i]["alerted"] = True
    for r in rows:
        save(r)
    return out


def janitor(db, cfg, deluge=None) -> list:
    """Remove a torrent this module started, and its download, once its seeding meets the
    tracker's rule (seed_done); never before, so no hit-and-run."""
    started = st.kv_list(db, "torrent:started:")
    if not started:
        return []
    deluge = deluge or Deluge(cfg)
    twins = st.kv_list(db, "torrent:twin:")
    released, gone = [], set()
    for row_id, d in started.items():
        ih = (d or {}).get("info_hash")
        if not ih:
            continue
        if ih in gone:  # a second row of one torrent, removed just now for the first
            st.kv_del(db, f"torrent:started:{row_id}")
            continue
        s = deluge.status(ih, ["progress", "ratio", "seeding_time", "state", "time_added"])
        if s and d.get("ts") and 0 < (s.get("time_added") or 0) < d["ts"] - 3600:
            # in Deluge long before this module "started" it: a torrent that was already there, taken
            # over by an older version. It and its download are not ours to remove.
            st.kv_del(db, f"torrent:started:{row_id}")
            st.log_event(db, row_id, "torrent_not_ours", {"info_hash": ih})
            continue
        if not s or not seed_done(s, cfg):
            continue  # still owed (or gone from Deluge by hand: left for a person to look at)
        # every row whose twin is a file of this torrent reads from it, whichever row started it
        users = {row_id} | {r for r, t in twins.items() if (t or {}).get("info_hash") == ih}
        if any((st.get(db, r) or {}).get("state") == "promoting" for r in users):
            continue  # a fill may be reading the download right now
        if not deluge.remove(ih, True):
            continue  # asked again at the next pass
        gone.add(ih)
        st.kv_del(db, f"torrent:started:{row_id}")
        st.log_event(db, row_id, "torrent_released",
                     {"info_hash": ih, "ratio": s.get("ratio"), "seeding_time": s.get("seeding_time")})
        released.append(row_id)
    return released


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m tiering.offload.torrent")
    ap.add_argument("--db", default=os.environ.get("TIERING_DB", ""))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("scan", help="find verified torrent twins of offloaded rows")
    sc.add_argument("--id", action="append", help="this row (repeatable); default: rows due")
    sc.add_argument("--limit", type=int, default=10)
    sub.add_parser("janitor", help="remove torrents whose seeding is done")
    a = ap.parse_args(argv)
    cfg = load_cfg()
    if cfg is None:
        print("torrent source is off: no torrent.json with \"enabled\": true")
        return 1
    if not a.db:
        print("--db or TIERING_DB is needed")
        return 2
    db = st.open_existing_db(a.db)
    try:
        res = scan(db, cfg, a.id, a.limit) if a.cmd == "scan" else janitor(db, cfg)
    finally:
        db.close()
    print(json.dumps(res, indent=1))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(main())
