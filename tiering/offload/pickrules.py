"""Pick rules from Penn 12-18/12-19: a replacement copy must keep every quality axis of our file
(resolution, channels, lossless, Atmos, HDR/DV/HDR10+, cut, no hardsub, not smaller); only English
audio matters; an AI upscale counts as a loss."""
# ruff: noqa: E701
import collections
import os
import re
LOSSLESS = re.compile(r"(?i)truehd|dts[ .:-]?hd[ .-]?ma|dts[ .:-]?x(?![a-z0-9])|flac|(?<![a-z])l?pcm(?![a-z])|remux")
CH = re.compile(r"(?<![0-9])([1-9])[ .]([01])(?![0-9])")
DV = re.compile(r"(?i)(?<![a-z0-9])(?:dv|dovi|dolby[ .-]?vision)(?![a-z0-9])")
HDR10P = re.compile(r"(?i)(?<![a-z0-9])(?:hdr10\+|hdr10plus|hdr10p)(?![a-z0-9])")
HDR = re.compile(r"(?i)(?<![a-z0-9])(?:hdr10\+?|hdr|hdr10plus|hdr10p)(?![a-z0-9])")
HLG = re.compile(r"(?i)(?<![a-z0-9])hlg(?![a-z0-9])")
ATMOS = re.compile(r"(?i)atmos")
REMUX = re.compile(r"(?i)(?<![a-z0-9])remux(?![a-z0-9])")
UPSCALE = re.compile(r"(?i)upscal|(?<![a-z0-9])ai(?![a-z0-9])")
HEVC = re.compile(r"(?i)x265|h[ .]?265|hevc|av1")
DUB = {"german", "french", "italian", "spanish", "dutch", "danish", "swedish", "norwegian", "finnish", "polish", "czech",
       "hungarian", "russian", "ukrainian", "turkish", "hindi", "tamil", "telugu", "korean", "japanese", "chinese", "portuguese", "dubbed"}
DL = re.compile(r"(?i)(?<![a-z0-9])(?<!web[-. _])dl(?![a-z0-9])")  # the DL of WEB-DL says nothing about the language

def name_english(t, lt):
    """False only when the name says the copy carries a dub alone: a language word or DUBBED with no MULTi/DUAL/DL."""
    return not (set(lt) & DUB) or bool(set(lt) & {"multi", "dual"}) or bool(DL.search(t))

def has_english(rec):
    """Our file has English sound: Radarr's audio languages say so, or (none listed) its name is not a lone dub."""
    al = ((rec.get("ours") or {}).get("audioLanguages") or "").lower()
    return "english" in al if al else name_english(rec.get("name") or "", rec.get("lang") or ())

def own_layers(o):
    dr = " ".join(str(o.get(k) or "") for k in ("videoDynamicRangeType", "videoDynamicRange")).upper()
    s = set()
    if "DV" in dr or "DOVI" in dr: s.add("dv")
    if "HDR10PLUS" in dr.replace(" ", "") or "HDR10+" in dr: s.add("hdr10+")
    if "HDR" in dr.replace("HDR10PLUS", "").replace("HDR10+", "") or "PQ" in dr: s.add("hdr")
    if "HLG" in dr: s.add("hlg")
    if s == {"dv"} and "HDR" in dr: s.add("hdr")
    return s

def name_layers(t):
    s = set()
    if DV.search(t): s.add("dv")
    if HDR10P.search(t): s.add("hdr10+")
    if HDR.search(t): s.add("hdr")
    if HLG.search(t): s.add("hlg")
    return s

def own_sound(o, name):
    codec = str(o.get("audioCodec") or "")
    try: ch = float(o.get("audioChannels")) if o.get("audioChannels") is not None else None
    except (TypeError, ValueError): ch = None
    return {"ch": ch, "lossless": bool(LOSSLESS.search(codec)) or bool(REMUX.search(name) and LOSSLESS.search(codec + " " + name)),
            "atmos": bool(ATMOS.search(codec)) or bool(ATMOS.search(name))}

def name_sound(t):
    chs = [int(a) + int(b) / 10 for a, b in CH.findall(t)]
    return {"ch": max(chs) if chs else None, "lossless": bool(LOSSLESS.search(t)), "atmos": bool(ATMOS.search(t))}

def h264_size(size, t, res=0, layers=()):
    """2160p and HDR video is HEVC (or newer) even when the name does not say so."""
    return size * (2 if HEVC.search(t) or (res or 0) >= 2160 or layers else 1)

def judge(rec, rel, edition_of, language_tags, frac=0.8):
    """(lost, unknown, gained) for one listing against our file: lists of axis words."""
    t, res, size = rel[0], rel[1], rel[2]
    o = rec.get("ours") or {}
    lost, unk, gain = [], [], []
    ce, lt = set(edition_of(t, rec["title"] or "") or ()), set(language_tags(t, rec["title"] or "") or ())
    if ce != set(rec.get("cut") or ()): lost.append("cut:" + ("+".join(sorted(ce)) or "plain"))
    # Penn 12-19: "we should just care that there is english audio": other tracks may come or go
    if has_english(rec) and not name_english(t, lt): lost.append("no English")
    if "hc" in lt and "hc" not in set(rec.get("lang") or ()): lost.append("hardsub")
    if UPSCALE.search(t) and not UPSCALE.search(rec.get("name") or ""): lost.append("upscale")
    src = rec.get("res") or 0
    if src and res and res < src: lost.append(f"{res}p")
    elif not (src and res): unk.append("res?")
    elif res > src: gain.append(f"{res}p")
    ol, nl = own_layers(o), name_layers(t)
    for layer in sorted(ol - nl):
        if layer == "hdr" and "dv" in nl: unk.append("hdr10?")  # a DV name often carries HDR10 too; the probe tells
        else: lost.append("no " + layer.upper())
    for layer in sorted(nl - ol): gain.append(layer.upper())
    os_, ns = own_sound(o, rec.get("name") or ""), name_sound(t)
    if os_["ch"]:
        if ns["ch"] is None: unk.append("ch?")
        elif ns["ch"] + 0.01 < os_["ch"]: lost.append(f"{ns['ch']}ch")
        elif ns["ch"] > os_["ch"] + 0.01: gain.append(f"{ns['ch']}ch")
    if os_["lossless"] and not ns["lossless"]: lost.append("lossy")
    elif ns["lossless"] and not os_["lossless"]: gain.append("lossless")
    if os_["atmos"] and not ns["atmos"]: lost.append("no Atmos")
    elif ns["atmos"] and not os_["atmos"]: gain.append("Atmos")
    if REMUX.search(t) and not REMUX.search(rec.get("name") or ""): gain.append("Remux")
    ours, up = rec.get("size") or 0, bool(src and res and res > src)
    # plain bytes at a higher resolution: a 3 GB 2160p re-encode is no gain over our 7 GB 1080p file
    if size and ours and (size < frac * ours if up else h264_size(size, t, res, nl) < frac * h264_size(ours, rec.get("name") or "", src, ol)): lost.append("smaller")
    return lost, unk, gain


# ---- a season's 2160p releases for the Sonarr tag 2160p (Penn 12-30), by name and listed size alone: what is really in the file is
# looked at when it is imported (substitute.uhd_why, classgate.file_why)
UHD_RATE = 15e9  # bytes per hour of play, at most
UHD_SMALL = 4e9  # below it is a small re-encode, not the service's own stream: only where nothing larger suits
X265 = re.compile(r"(?i)[xh][ .]?265|hevc")  # HEVC above lets AV1 through
WEB = re.compile(r"(?i)(?<![a-z0-9])web(?:[ .-]?(?:dl|rip))?(?![a-z0-9])")
TEN = re.compile(r"(?i)10[ .-]?bit")
FULL = re.compile(r"(?i)complete[ .]+(?:uhd|blu|bd)|bdmv|(?<![a-z0-9])(?:iso|mp4)(?![a-z0-9])")
FIXED = re.compile(r"(?i)repack|proper")
SOUNDS = [(re.compile("(?i)" + rx), name, gate) for rx, name, gate in (  # gate: (codec, profile) as classgate has it
    (r"truehd", "TrueHD", None), (r"dts[ .:-]?x(?![a-z0-9])", "DTS:X", ("dts", "DTS-HD MA + DTS:X")), (r"dts[ .:-]?hd", "DTS-HD", ("dts", "DTS-HD MA")),
    (r"ddp|dd\+|e[ .-]?ac-?3", "DD+", ("eac3", None)), (r"(?<![a-z0-9])aac", "AAC", ("aac", "LC")), (r"flac", "FLAC", ("flac", None)),
    (r"opus", "Opus", ("opus", None)), (r"(?<![a-z0-9])dts", "DTS", ("dts", "DTS")), (r"(?<![a-z0-9])(?:dd|ac-?3)(?![a-z+])", "DD", ("ac3", None)))]
HDR10P_MAY_GO = {t.strip().lower() for t in os.environ.get("TIERING_HDR10P_MAY_GO", "").split("|") if t.strip()}  # titles where the owner lets HDR10+ go when Dolby Vision and HDR10 stay
UHD_HDR = {"DV + HDR10": "hdr10-dv8", "HDR10+": "hdr10-none", "HDR10": "hdr10-none", "SDR 10 bit": "sdr-none"}  # best first: the format it promises

AVC = re.compile(r"(?i)[xh][ .]?264|(?<![a-z0-9])avc(?![a-z0-9])")
AVI_KEEPS, AVI_WANTS = 0.85, 0.8  # what stays on disk of a release that replaces an .avi is at most this share of the .avi; of one resolution one under the second share goes first
AVI_BIG = "it would keep more on disk than 85 % of our file"
INTERLACED = re.compile(r"(?i)(?:1080|576|480)i(?![a-z0-9])")

def uhd_says(t):
    """(HDR kind, sound, its gate word, channels, Atmos) by the name."""
    layers, s = name_layers(t), name_sound(t)
    base = "HDR10+" if "hdr10+" in layers else "HDR10" if "hdr" in layers else "HLG" if "hlg" in layers else None
    hdr = ("DV + HDR10" if base and base != "HLG" else "DV without HDR10") if "dv" in layers else base or ("SDR 10 bit" if TEN.search(t) else "no HDR named")
    name, gate = next(((n, g) for rx, n, g in SOUNDS if rx.search(t)), (None, None))
    atmos = s["atmos"] or bool(re.search(r"(?i)ddpa(?![a-z])", t))  # here only: the movies' rules do not know the word
    if name == "TrueHD" and s["ch"]: gate = ("truehd", f"{int(s['ch']) + 1}ch")
    if name == "DD+" and atmos: gate = ("eac3", "Dolby Digital Plus + Dolby Atmos")
    return hdr, name, gate, s["ch"], atmos

def uhd_unfit(t, size, hours, rec, gate):
    """Why this listing may not take the place of our episode `rec`, None when it may. gate(format, sound): why that is not proven."""
    from . import newznab as N
    hdr, sound, word, ch, atmos = uhd_says(t)
    if FULL.search(t): return "a whole disc or MP4"
    if not X265.search(t): return "HEVC not named"
    if hdr not in UHD_HDR: return hdr
    if not N.english_kept(t, rec["title"], frozenset(rec["lang"])): return "a dub alone or burned-in subtitles"
    if not sound or not ch: return "sound not named"
    if ch < 5.1: return "no surround sound"
    if size > UHD_RATE * hours: return "over 15 GB per hour"
    why = gate(f"mkv-hevc-10b-{UHD_HDR[hdr]}-prog-nocc-v1-uhd", word)
    if why: return why
    lost, unk, _ = judge(rec, [t, 2160, size], N.edition_of, N.language_tags)
    lost = [x for x in lost if not (atmos and x == "no Atmos")]
    if hdr == "DV + HDR10" and (rec["title"] or "").lower() in HDR10P_MAY_GO: lost = [x for x in lost if x != "no HDR10+"]
    return "worse than ours: " + ", ".join(lost + unk) if lost or unk else None

def uhd_picks(eps, title, gate, group=None):
    """One season, eps: {episode: (our record, hours of play, [(name, size), ...])} -> {episode: ([(name, size), ...] best first, "" or why it
    stays 1080p)}. A release line (group, source, HDR, sound, languages) stays together where it can: first the `group` the season has
    already, then the lines with half the season or more, then Atmos, the better HDR, plain English, more episodes, more channels, the
    larger files. Small re-encodes come after those, remuxes last. With one suitable release only there is no way back when that upload
    is lost: nothing is picked."""
    from . import newznab as N
    from .qualify import _group
    lines, out, no = collections.defaultdict(dict), {}, {}
    for k, (rec, hours, names) in eps.items():
        out[k], no[k] = [], collections.Counter()
        for t, size in names:
            why = uhd_unfit(t, size, hours, rec, gate)
            if why:
                no[k][why] += 1
                continue
            hdr, sound, _, ch, atmos = uhd_says(t)
            src = "remux" if REMUX.search(t) else "web" if WEB.search(t) else "encode"
            lines[src, _group(t), hdr, sound, ch, atmos, "+".join(sorted(N.language_tags(t, title)))].setdefault(k, []).append((t, size))
    def rank(line):
        (src, g, hdr, _, ch, atmos, lang), x = line
        size, hours = sum(max(z for _, z in v) for v in x.values()), sum(eps[k][1] for k in x)
        return (src == "remux", size < UHD_SMALL * hours, bool(group) and g != group, 2 * len(x) < len(eps), not atmos, list(UHD_HDR).index(hdr),
                bool(lang), -len(x), -ch, -size)
    for _, x in sorted(lines.items(), key=rank):
        for k, v in x.items(): out[k] += sorted(v, key=lambda r: (not FIXED.search(r[0]), -r[1]))
    return {k: two_or_none(v, no[k], "2160p release") for k, v in out.items()}

def kept(size):
    """Bytes of a release that stay on disk, at most: the head (20 %) and the tail (ops.plan_layout)."""
    return int(size * 0.2) + (32 << 20)

def two_or_none(ok, no, what):
    if len(ok) > 1: return ok, ""
    if ok: return [], f"one suitable {what} only, nothing to go back to: {ok[0][0]}"
    return [], f"no suitable {what} " + (f"among {sum(no.values())}: " + ", ".join(f"{w} ({n})" for w, n in no.most_common(3)) if no else "is listed")

def avi_unfit(t, size, rec, gate):
    """As `uhd_unfit`, for the place of an .avi of ours: H.264 or HEVC, SDR, up to 1080p."""
    from . import newznab as N, qualify
    res, hevc = N.parse_resolution(t) or 480, X265.search(t)
    if FULL.search(t) or INTERLACED.search(t): return "a whole disc, MP4 or interlaced"
    if res > 1080: return "over 1080p"
    if not hevc and not AVC.search(t): return "H.264 or HEVC not named"
    if name_layers(t): return "HDR"
    if not N.english_kept(t, rec["title"], frozenset(rec["lang"])): return "a dub alone or burned-in subtitles"
    if size > qualify.size_limit(rec): return "over 5 GB larger than ours"
    why = gate(f"mkv-{'hevc' if hevc else 'avc'}-{10 if TEN.search(t) else 8}b-sdr-none-prog-nocc-v1-hd", uhd_says(t)[2] or ("ac3", None))
    if why: return why
    lost, unk, _ = judge(rec, [t, res, size], N.edition_of, N.language_tags)
    if (own_sound(rec["ours"], "")["ch"] or 0) <= 2: unk = [x for x in unk if x != "ch?"]  # any sound covers stereo; the import looks
    if lost or unk: return "worse than ours: " + ", ".join(lost + unk)
    return AVI_BIG if kept(size) > AVI_KEEPS * rec["size"] else None  # last: everything else about it suits

def avi_picks(eps, gate, group=None):
    """For .avi files of ours; `eps`, `group` and the answer as `uhd_picks`. Only releases that free disk space: 1080p, else 720p, else SD;
    of one resolution the season's `group` first (none yet: the one with the most episodes), then the better picture by its size."""
    from . import newznab as N
    from .qualify import _group
    fit, no, res, lines = {}, {}, lambda t: N.parse_resolution(t) or 480, collections.defaultdict(dict)
    for k, (rec, _, names) in eps.items():
        rec, fit[k], no[k] = {**rec, "res": rec["res"] or 480}, [], collections.Counter()
        for t, size in names:
            why = avi_unfit(t, size, rec, gate)
            if why: no[k][why] += 1
            else: fit[k].append((t, size))
        for t, size in fit[k]:
            if res(t) == max(res(x) for x, _ in fit[k]) and _group(t): lines[_group(t)][k] = h264_size(size, t)
    group = group or max(lines, key=lambda g: (len(lines[g]), sum(lines[g].values())), default=None)
    for k, v in fit.items(): v.sort(key=lambda r: (-res(r[0]), kept(r[1]) > AVI_WANTS * eps[k][0]["size"], _group(r[0]) != group, -h264_size(r[1], r[0])))
    return {k: two_or_none(v, no[k], "release") for k, v in fit.items()}
