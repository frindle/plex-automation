"""InfluxDB v2 line protocol, bounded on-disk spool and writer (stdlib only).

Conventions (same as the home unraid_influx pusher): line protocol over HTTP /api/v2/write with ns precision;
one fixed type per field (ints carry the i suffix and are always ints, floats are always floats); idempotent slot
timestamps (time floored to the interval); new lines go to a bounded spool on disk BEFORE the flush, and the flush
is oldest-first with backoff. The token is never logged and no response body is ever echoed.
"""
import hashlib
import math
import os
import shutil
import urllib.error
import urllib.parse
import urllib.request

BATCH_MAX = 5000
SPOOL_MAX_BYTES = 16 * 1024 * 1024
REJECT_KEEP = 20
BACKOFF_BASE_S = 30.0
BACKOFF_MAX_S = 600.0
HTTP_TIMEOUT = 10.0


def esc_name(s):
    return str(s).replace("\\", "/").replace("\n", " ").replace("\r", " ").replace(",", "\\,").replace(" ", "\\ ")


def esc_tag(s):
    return (str(s).replace("\\", "/").replace("\n", " ").replace("\r", " ")
            .replace(",", "\\,").replace("=", "\\=").replace(" ", "\\ "))


def esc_str(s):
    return str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("\r", " ")


def fmt_field(v):
    """Line-protocol field value, or None when it cannot be represented (None, NaN, inf)."""
    if v is None:
        return None
    if isinstance(v, bool):
        return "t" if v else "f"
    if isinstance(v, int):
        return f"{v}i"
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return None
        return repr(v)
    return '"' + esc_str(v) + '"'


def make_line(measurement, tags, fields, ts_ns):
    """One line, or None when there is no usable field. Tags sorted; empty tag values dropped."""
    fs = []
    for k in sorted(fields):
        f = fmt_field(fields[k])
        if f is not None:
            fs.append(f"{esc_tag(k)}={f}")
    if not fs:
        return None
    ts = [f"{esc_tag(k)}={esc_tag(v)}" for k, v in sorted(tags.items()) if v not in (None, "")]
    head = esc_name(measurement) + ("," + ",".join(ts) if ts else "")
    return f"{head} {','.join(fs)} {int(ts_ns)}"


def fnum(v):
    """float or None (a fixed float field type)."""
    try:
        if v is None or v == "" or isinstance(v, bool):
            return None
        x = float(v)
        return None if math.isnan(x) or math.isinf(x) else x
    except (TypeError, ValueError):
        return None


def inum(v):
    """int or None (a fixed integer field type)."""
    x = fnum(v)
    return None if x is None else int(x)


def slot_ns(now, interval):
    """Start of the interval slot containing `now`, in ns (integer maths: the same for every run in the slot)."""
    return int(now // interval) * int(interval) * 1_000_000_000


def hash_offset_ns(key):
    """Stable sub-second offset (0 to 999,999,999 ns) from a hash of `key`: unique-ish, idempotent on rewrite."""
    return int(hashlib.sha1(str(key).encode()).hexdigest()[:12], 16) % 1_000_000_000


def emit(out, measurement, tags, fields, ts):
    ln = make_line(measurement, tags, fields, ts)
    if ln:
        out.append(ln)


def split_unescaped(s, sep):
    """Split on `sep` ignoring backslash-escaped ones."""
    parts, cur, i = [], [], 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s):
            cur.append(s[i:i + 2])
            i += 2
            continue
        if c == sep:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    parts.append("".join(cur))
    return parts


def line_shape(line):
    """(measurement, [tag keys], [field keys]) of one line; never any value."""
    head = split_unescaped(line, " ")
    keys = split_unescaped(head[0], ",")
    fields = split_unescaped(head[1], ",") if len(head) > 1 else []
    return (keys[0], [split_unescaped(t, "=")[0] for t in keys[1:]],
            [split_unescaped(f, "=")[0] for f in fields])


class Writer:
    def __init__(self, url, org, bucket, token):
        self.url, self.org, self.bucket, self._token = url.rstrip("/"), org, bucket, token

    def __repr__(self):
        return "Writer(<url>, <token>)"

    def write(self, body, timeout=HTTP_TIMEOUT):
        """-> (kind, detail), kind in ok | rejected | auth | retry."""
        q = urllib.parse.urlencode({"org": self.org, "bucket": self.bucket, "precision": "ns"})
        req = urllib.request.Request(
            f"{self.url}/api/v2/write?{q}", data=body.encode(), method="POST",
            headers={"Authorization": f"Token {self._token}", "Content-Type": "text/plain; charset=utf-8",
                     "User-Agent": "media-metrics/1"})
        try:
            with urllib.request.urlopen(req, timeout=timeout):
                return "ok", ""
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return "auth", f"HTTP {e.code}"
            if e.code in (400, 413, 422):
                return "rejected", f"HTTP {e.code}"
            return "retry", f"HTTP {e.code}"
        except (urllib.error.URLError, OSError, ValueError) as e:
            return "retry", type(e).__name__


class Spool:
    """Bounded on-disk spool of line-protocol batches (one file per batch, named by sequence number)."""

    def __init__(self, path, max_bytes=SPOOL_MAX_BYTES, log=None):
        self.dir = os.fspath(path)
        self.max_bytes = max_bytes
        self.log = log or (lambda m: None)
        self.fails = 0
        self.next_try = 0.0
        self.last_error = ""

    def files(self):
        try:
            return sorted(os.path.join(self.dir, n) for n in os.listdir(self.dir) if n.endswith(".lp"))
        except OSError:
            return []

    def _next_seq(self):
        names = [os.path.basename(f) for f in self.files()]
        last = max((int(n[:-3]) for n in names if n[:-3].isdigit()), default=0)
        return max(last, getattr(self, "_seq", 0)) + 1

    def add(self, lines):
        """Write the lines (before any flush). Returns the number of points dropped to stay under the cap."""
        os.makedirs(self.dir, exist_ok=True)
        for i in range(0, len(lines), BATCH_MAX):
            seq = self._next_seq()
            self._seq = seq
            f = os.path.join(self.dir, f"{seq:012d}.lp")
            tmp = f + ".tmp"
            with open(tmp, "w") as fh:
                fh.write("\n".join(lines[i:i + BATCH_MAX]) + "\n")
            os.replace(tmp, f)
        dropped = 0
        files = self.files()
        total = sum(os.path.getsize(f) for f in files)
        while total > self.max_bytes and len(files) > 1:
            f = files.pop(0)
            total -= os.path.getsize(f)
            with open(f) as fh:
                n = fh.read().count("\n")
            os.unlink(f)
            dropped += n
            self.log(f"ERROR spool over cap: dropped oldest batch ({n} points)")
        return dropped

    def flush(self, writer, now):
        """Oldest first; stops at the first failure so order is kept. Returns (points_sent, error_or_None)."""
        files = self.files()
        if not files:
            self.fails, self.next_try = 0, 0.0
            return 0, None
        if now < self.next_try:
            return 0, f"backoff {int(self.next_try - now)}s ({self.last_error})"
        sent = 0
        for f in files:
            with open(f) as fh:
                body = fh.read()
            n = body.count("\n")
            kind, detail = writer.write(body.rstrip("\n"))
            if kind == "ok":
                os.unlink(f)
                sent += n
                continue
            if kind == "rejected":
                rej = os.path.join(self.dir, "rejected")
                os.makedirs(rej, exist_ok=True)
                shutil.move(f, os.path.join(rej, os.path.basename(f)))
                for old in sorted(os.listdir(rej))[:-REJECT_KEEP]:
                    os.unlink(os.path.join(rej, old))
                self.log(f"ERROR influx rejected a batch ({n} points): {detail}; kept under rejected/")
                continue
            self.fails += 1
            self.next_try = now + min(BACKOFF_BASE_S * 2 ** (self.fails - 1), BACKOFF_MAX_S)
            self.last_error = detail
            return sent, detail
        self.fails, self.next_try, self.last_error = 0, 0.0, ""
        return sent, None
