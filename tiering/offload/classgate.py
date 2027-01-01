"""Offload by file class instead of by path list. fill() works out a few files' class per pass
(ffprobe plus the rebuild gate, cached by size+mtime); ok() is cache-only and says whether a
row's class and sound are allowed. The promote jobs write ALLOWED after all six tests passed
({"classes": [...], "audio_class": {class: [[codec, profile], ...] more sounds}, "sound_only": {class not in
"classes": [[codec, profile], ...] its only sounds}, "gate": tag});
the cache has the job format (path -> [size, mtime_ns, class, audio, gate tag, gate refusal])."""
import hashlib
import json
import logging
import os
import subprocess
import threading
import time

from . import fmtwatch, formats, paths, stitch

log = logging.getLogger("tiering")
ALLOWED = "/state/reach-scan/offload-gated-allowed.json"
CACHE = "/state/reach-scan/offload-gated-class-cache.json"
REPORT = "/state/reach-scan/movies-v4-report.json"  # as-is movies; over 14 days old = no movies
REPORT_DAYS = 14
SETTLE = 900  # a file first classed less than this ago is not admitted (test-restore window)
# refusals a busy disk or GPU also gives: asked again after RETRY, never kept
BUSY = (*fmtwatch.TRANSIENT, "no GPU encoder opens", "mp4 stitch cannot read", "not Matroska stitch can read")
RETRY = 6 * 3600  # s until a file whose check ended in an error is tried again


def gate_tag():
    """Hash of the offload code: a deploy changes it, so allowed classes wait for the promote jobs."""
    d = os.path.dirname(__file__)
    try:
        return hashlib.sha1(b"".join(open(os.path.join(d, n), "rb").read()
                                     for n in sorted(os.listdir(d)) if n.endswith(".py"))).hexdigest()[:12]
    except OSError:
        return "?" + str(time.time())  # never equals a written tag


def _load(path, kind):
    try:
        with open(path) as f:
            v = json.load(f)
        return v if isinstance(v, kind) else None
    except (OSError, ValueError):
        return None


def _streams(path, *deeper):
    r = subprocess.run(["nice", "-n", "19", "ffprobe", "-v", "error", *deeper, "-show_streams", "-of", "json", path],
                       capture_output=True, text=True, timeout=120, check=True)
    return json.loads(r.stdout).get("streams", [])


def facts(path):
    """(class, [[audio codec, profile], ...]) or None when there is no video stream."""
    ss = _streams(path)
    if any(s.get("codec_name") == "dts" and not s.get("profile") for s in ss):  # the normal probe ends before some DTS profiles show
        ss = _streams(path, "-probesize", "300M", "-analyzeduration", "120M")
    vs = [s for s in ss if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    if not vs:
        return None
    s = vs[0]
    cont = {".mkv": "mkv", ".mp4": "mp4", ".m4v": "mp4", ".avi": "avi"}.get(
        os.path.splitext(path)[1].lower(), os.path.splitext(path)[1].lower().strip(".") or "none")
    if cont == "mkv":  # track count from the container, as the gate counts it
        m = stitch.MkvLayout(path)
        try:
            nvt = sum(1 for t in m.tracks.values() if t["type"] == 1)
        finally:
            m.f.close()
    else:
        nvt = len(vs)
    codec = {"h264": "avc", "hevc": "hevc", "av1": "av1"}.get(s.get("codec_name"), str(s.get("codec_name")))
    pf = s.get("pix_fmt") or ""
    bits = "12" if "12" in pf else "10" if "10" in pf else "8"
    trc = s.get("color_transfer") or ""
    hdr = "hdr10" if trc == "smpte2084" else "hlg" if trc == "arib-std-b67" else "sdr"
    dv = "none"
    for sd in s.get("side_data_list") or []:
        if "dovi" in str(sd.get("side_data_type", "")).lower():
            dv = "dv%s" % sd.get("dv_profile", "x")
    fld = "int" if s.get("field_order") in ("tt", "bb", "tb", "bt") else "prog"
    cc = "cc" if s.get("closed_captions") else "nocc"
    res = "hd" if int(s.get("height") or 0) <= 1088 else "uhd"  # the HEVC pack proved <= 1088 lines only
    cls = f"{cont}-{codec}-{bits}b-{hdr}-{dv}-{fld}-{cc}-v{nvt}-{res}"
    return cls, [[a.get("codec_name"), f"{a.get('channels')}ch" if a.get("codec_name") == "truehd" else
                  (a.get("profile") or ("?" if a.get("codec_name") == "dts" else None))  # "?": looked further, still no name
                  if a.get("codec_name") in formats.PROFILED else None]
                 for a in ss if a.get("codec_type") == "audio"]


def rebuild_why(path, cls):
    if cls.startswith("mkv-"):
        return stitch.rebuild_blockers(path)
    if cls.startswith("mp4-"):
        from . import mp4stitch
        return mp4stitch.blockers(path, gpu=True)
    return f"{cls.split('-')[0]} has no GPU rebuild"


def file_why(path):
    """Why this file's format or one of its sounds is not proven on the running code, None when all are."""
    return not_proven(*(facts(path) or ("no picture", [])))


def _sound_why(allowed, cls, audio):
    return formats.audio_why(audio, formats.PROVEN.get(cls, []) + allowed["audio_class"].get(cls, []),
                             allowed.get("sound_only", {}).get(cls))


def not_proven(cls, audio):
    g = ClassGate({})
    g.refresh()
    if cls not in g.allowed["classes"]:
        return f"format not proven: {cls}"
    return _sound_why(g.allowed, cls, audio)


class ClassGate:
    def __init__(self, path_map, is_test=lambda id: False, allowed_file=ALLOWED, cache_file=CACHE,
                 report_file=REPORT, clock=time.time):
        self.path_map, self.is_test, self.clock = path_map, is_test, clock
        self.allowed_file, self.cache_file, self.report_file = allowed_file, cache_file, report_file
        self.gate = gate_tag()
        self.allowed, self.cache, self.movies = None, {}, None
        self.extra = set()  # whole movies the report does not call as-is that the runner admits tonight (Runner._exact_admit)
        self._cache_stamp = None
        self._bg = None
        self.disk = {}  # library path -> disk path, filled by fill(): ok() runs for every row on every pass
        self.retry = {}  # disk path -> when to try again after an error

    def refresh(self):
        """Start of a pass. A broken, empty or other-deploy allowed file admits nothing."""
        a = _load(self.allowed_file, dict)
        cl = a.get("classes") if a else None
        ac = a.get("audio_class") if a else None
        ok = bool(cl) and isinstance(cl, list) and a.get("gate") == self.gate
        full = {c for c in cl if isinstance(c, str)} | set(formats.PROVEN) if ok else set()
        so = a.get("sound_only") if ok else None
        tw = a.get("twins") if ok else None
        # a class tested without a file of every sound: open for the tested sounds only. Kept out of "classes", so
        # a job that drops this key closes the class; a class in both is fully proven
        only = {k: v for k, v in so.items() if isinstance(v, list) and k not in full} if isinstance(so, dict) else {}
        self.allowed = {
            "classes": full | set(only),
            # picture classes whose live rebuild misses the picture mark: open only for a file with two identical uploads
            # besides its own (qualify need_twins), so a dead piece goes on in the same bytes. Not in "classes": a
            # replacement or a backup in such a class is still one of a format that is not proven
            "twins": {c for c in tw if isinstance(c, str)} - full - set(only) if ok and isinstance(tw, list) else set(),
            "sound_only": only,
            "audio_class": {k: v for k, v in ac.items() if isinstance(v, list)} if ok and isinstance(ac, dict) else {},
        }
        try:
            st = os.stat(self.cache_file)
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = None
        if stamp != self._cache_stamp and not (self._bg and self._bg.is_alive()):
            self._cache_stamp = stamp
            self.cache = {k: v for k, v in (_load(self.cache_file, dict) or {}).items() if isinstance(v, list) and len(v) > 5}
        rep = _load(self.report_file, list)
        fresh = False
        try:
            fresh = time.time() - os.path.getmtime(self.report_file) <= REPORT_DAYS * 86400
        except OSError:
            pass
        self.movies = {j.get("id") for j in rep if isinstance(j, dict) and j.get("class") == "as-is"} if rep and fresh else set()

    def _path(self, row):
        """The disk path of an eligible whole row, else None."""
        lp = row.get("lib_path")
        if row.get("state") != "whole" or not lp or "/adult" in lp.lower():
            return None
        if row.get("kind") == "movie" and row["id"] not in (self.movies or ()) and row["id"] not in self.extra:
            return None
        if row.get("kind") not in ("movie", "episode"):
            return None
        if lp not in self.disk:
            d = self._look(lp)
            if len(d) != 1:
                return None
            self.disk[lp] = d[0]
        return self.disk[lp]

    def _look(self, lp):
        return paths.disk_paths(lp, self.path_map) if self.path_map else [lp]

    def ok(self, row):
        """May this row be offloaded by class? Disk is touched only for a row that passed everything else.
        A half-done offload (resume) needs only its facts from before the swap (its library path may be the tierfs link
        already): classified, and no rebuild refusal. A test's own row is its setup's business."""
        if row.get("state") == "offloading":
            es = [self.cache.get(p) for p in self._look(row.get("lib_path") or "")]
            return len(es) == 1 and bool(es[0] and len(es[0]) > 6 and es[0][4] and not es[0][5]) and not self.is_test(row["id"])
        if not self.allowed or not self.allowed["classes"]:
            return False
        lp = row.get("lib_path")
        p = self._path(row) if lp in self.disk else None
        e = p and self.cache.get(p)
        if not e or (row.get("size") and row["size"] != e[0]):
            return False
        cls = e[2]
        if e[4] != self.gate or e[5] or not (cls in self.allowed["classes"] or self.by_twins(row)):
            return False
        if _sound_why(self.allowed, cls, e[3]):
            return False
        if len(e) < 7 or self.clock() - e[6] < SETTLE:  # a job's entry has no time yet: fill() stamps it
            return False
        try:
            st = os.stat(p)
        except OSError:
            st = None
        if not st or self._look(lp) != [p]:  # moved to another disk, or there twice now
            self.disk.pop(lp, None)
            return False
        return e[0] == st.st_size and e[1] == st.st_mtime_ns and not self.is_test(row["id"])

    def by_twins(self, row):
        """True when this file's class is open only with two identical uploads besides the file's own."""
        e = self.cache.get(self.disk.get(row.get("lib_path")))
        return bool(e and self.allowed and e[2] in self.allowed.get("twins", ()))

    def closed(self, row):
        """True when this file's class was worked out and is not offloadable now (format or sound off, a rebuild refusal)."""
        e = self.cache.get(self.disk.get(row.get("lib_path")))
        if not e or len(e) < 7 or not self.allowed or not self.allowed["classes"] or e[4] != self.gate:
            return False
        return bool(e[5] or not (e[2] in self.allowed["classes"] or self.by_twins(row))
                    or _sound_why(self.allowed, e[2], e[3]))

    def fill(self, rows, limit=2):
        """Work out the class (and the rebuild gate for an allowed class) of up to `limit` files. A file with no
        entry goes before the ones a deploy only has to gate again, and gets its class while the gate is closed too."""
        ok = self.allowed["classes"] | self.allowed.get("twins", set()) if self.allowed else set()
        done = 0
        rows = [(r, p) for r in rows if (p := self._path(r))]
        rows.sort(key=lambda x: (x[0].get("kind") != "movie", x[1] in self.cache))
        for row, path in rows:
            if self.clock() < self.retry.get(path, 0):
                continue
            try:
                st = os.stat(path)
            except OSError:
                self.disk.pop(row["lib_path"], None)
                continue
            e = self.cache.get(path)
            # a TrueHD entry without its channel count or a DTS one without its profile (an older one, or a job's) is worked out again
            fresh = (e and e[0] == st.st_size and e[1] == st.st_mtime_ns
                     and ["truehd", None] not in e[3] and ["dts", None] not in e[3])
            if fresh and (e[2] not in ok or (e[4] == self.gate and len(e) > 6)):
                continue
            if self.is_test(row["id"]):
                continue
            done += 1  # every attempt counts, failures too
            try:
                if not fresh:
                    r = facts(path)
                    e = self.cache[path] = ([st.st_size, st.st_mtime_ns, r[0], r[1], None, None, self.clock()] if r else
                                            [st.st_size, st.st_mtime_ns, "none", [], None, "no class", self.clock()])
                if e[2] in ok:
                    why = rebuild_why(path, e[2])
                    if why and why.startswith(BUSY):
                        raise OSError(why)
                    e[6:] = [self.clock()]
                    e[5], e[4] = why, self.gate  # the refusal first: ok() reads this entry from the pass thread
            except Exception as ex:  # noqa: BLE001
                log.warning("class of %s not worked out: %s", row["id"], type(ex).__name__)
                self.retry[path] = self.clock() + RETRY  # not cached: a busy disk or GPU is no property of the file
            if done >= limit:
                break
        if done:
            tmp = f"{self.cache_file}.tmp{os.getpid()}"
            with open(tmp, "w") as fh:
                json.dump(self.cache, fh)
            os.replace(tmp, self.cache_file)
            self._cache_stamp = None  # reloaded next pass
        return done

    def fill_bg(self, rows):
        """fill() off the pass thread, one at a time: ffprobe and the rebuild gate read files for a while."""
        if not (self._bg and self._bg.is_alive()):
            self._bg = threading.Thread(target=self.fill, args=(list(rows), 20), daemon=True)
            self._bg.start()
