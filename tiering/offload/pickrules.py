"""Pick rules from Penn 12-18/12-19: a replacement copy must keep every quality axis of our file
(resolution, channels, lossless, Atmos, HDR/DV/HDR10+, cut, no hardsub, not smaller); only English
audio matters; an AI upscale counts as a loss."""
# ruff: noqa: E701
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

