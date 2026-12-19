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
    return Meta(name, pl, pieces, files, off, hashlib.sha1(raw[s:e]).hexdigest(), single)


# --- Jackett ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Result:
    title: str
    size: int
    link: str
    seeders: int
    indexer: str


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


def _fetch(get, url):
    try:
        return (get or _default_get)(url, 30)
    except Exception as e:  # the url holds the API key: say only what failed
        raise OSError(f"jackett request failed: {type(e).__name__}") from None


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
            seeders = int(attrs.get("seeders") or 0)
        except ValueError:
            continue
        link = it.findtext("link")
        if link:
            out.append(Result(it.findtext("title") or "", size, link, seeders,
                              it.findtext("jackettindexer") or ""))
    return out


def fetch_torrent(cfg, link, *, get=None) -> bytes:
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
    return sorted(exact, key=lambda r: (_norm(r.title) != _norm(name), -r.seeders))


def find_twin(cfg, row, read_local, have, *, search=None, fetch=None):
    search_fn, fetch_fn = search or globals()["search"], fetch or fetch_torrent
    try:
        cands = _candidates(cfg, row, search_fn)[:cfg.max_candidates]
    except OSError as e:
        log.info("torrent twin %s: search failed (%s)", row["id"], e)
        return None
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
            "total": meta.total, "title": r.title, "indexer": r.indexer, "seeders": r.seeders,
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
                           decode_utf8=True, automatic_reconnect=False, timeout=20)


def _broken(e):
    return isinstance(e, OSError) or type(e).__name__ in ("ConnectionLostException", "BadLoginError")


class Deluge:
    def __init__(self, cfg, client_factory=None):
        self.cfg = cfg
        self._factory = client_factory or _client_factory
        self._c = None

    def _call(self, method, *args):
        for attempt in (0, 1):
            try:
                if self._c is None:
                    self._c = self._factory(self.cfg)
                    self._c.connect()
                return self._c.call(method, *args)
            except Exception as e:
                if attempt or not _broken(e):
                    raise
                self._c = None  # reconnect once

    def add(self, raw, opts=None) -> str:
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
        tid = got or tid  # None: Deluge already has it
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

    def status(self, tid, keys) -> dict:
        return self._call("core.get_torrent_status", tid, keys) or {}

    def remove(self, tid, remove_data) -> bool:
        return bool(self._call("core.remove_torrent", tid, remove_data))

    def torrents(self, keys=None) -> dict:
        return self._call("core.get_torrents_status", {"label": self.cfg.label},
                          keys or STATUS_KEYS) or {}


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
    return path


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
            s = self.deluge.status(ih, ["pieces", "progress", "state", "save_path"])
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
        base = self.cfg.save_dir_local + sp[len(dd):] if sp.startswith(dd) else sp
        try:
            with open(_local_path(self.cfg, tw, base), "rb") as f:
                f.seek(off)
                data = f.read(n)
        except OSError:
            raise NotYet("file not readable yet") from None
        if len(data) != n:
            raise NotYet("short read")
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
        if st.kv_get(db, key) and deluge.status(twin["info_hash"], ["state"]):
            return True
        seed_file(cfg, twin, read_local, have)
        with open(twin["torrent_file"], "rb") as f:
            raw = f.read()
        deluge.add(raw)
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
