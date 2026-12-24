"""Read-only probe of what an "interlaced" Matroska video really is, from headers and slice headers (no decode):
HEVC VUI field_seq_flag / frame_field_info_present_flag, profile_tier_level scan flags, picture timing SEI pic_struct,
picture height and picture rate; H.264 frame_mbs_only, MBAFF and the field_pic_flag mix of the pictures."""

from __future__ import annotations

import collections
import statistics

from . import stitch as st

# HEVC pic_struct (table D.2): fields, frames shown as two fields, and fields paired with a neighbour
HEVC_FIELD = {1: "top field", 2: "bottom field", 9: "top paired with the previous bottom", 10: "bottom paired with the previous top",
              11: "top paired with the next bottom", 12: "bottom paired with the next top"}
HEVC_FRAME_IL = {3: "frame, top field first", 4: "frame, bottom field first", 5: "top, bottom, top repeated",
                 6: "bottom, top, bottom repeated"}


def hevc_ptl_scan(nal: bytes):
    """(general_progressive_source_flag, general_interlaced_source_flag) of an HEVC SPS"""
    rb = st._unesc(nal[2:])
    return (rb[6] >> 7) & 1, (rb[6] >> 6) & 1


def hevc_pic_struct(nal: bytes):
    """pic_struct of a prefix SEI NAL's picture timing message, or None (the message starts with it when the VUI's
    frame_field_info_present_flag is 1; with it 0 there is none to read)"""
    if (nal[0] >> 1) & 0x3F != 39:
        return None
    b, i = st._unesc(nal[2:]), 0
    try:
        while i + 2 < len(b):
            t = 0
            while b[i] == 0xFF:
                t, i = t + 255, i + 1
            t, i = t + b[i], i + 1
            n = 0
            while b[i] == 0xFF:
                n, i = n + 255, i + 1
            n, i = n + b[i], i + 1
            if t == 1:
                return b[i] >> 4
            i += n
    except IndexError:  # cut short: this NAL says nothing, the sample's other pictures still count
        pass
    return None


def packets(m, frac=0.4, secs=15.0, cap=900):
    """[(seconds, key, data)] of the video track from the cue nearest frac of the way in, in file order"""
    cues = m.vcues()
    lo = cues[min(len(cues) - 1, int(len(cues) * frac))][1]
    sc, out = m.scale / st.NS, []
    for _p, _e, _ts, blocks in m.clusters(lo, m.end, strict=False):
        for tr, t, key, d, _du in blocks:
            if tr == m.vtrack:
                out.append((t * sc, key, d))
        if len(out) >= cap or (out and out[-1][0] - out[0][0] >= secs):
            break
    return out


def rate(pk) -> float:
    """pictures a second as the packets' display times say"""
    ts = sorted(x[0] for x in pk)
    d = [b - a for a, b in zip(ts, ts[1:]) if b > a]
    return round(1 / statistics.median(d), 2) if d else 0.0


def hevc_form(m, vt, pk) -> dict:
    n = st.parse_cp(vt["codec"], vt["private"])["nal_len"]
    sps = next(x for x in st.parse_cp(vt["codec"], vt["private"])["nals"] if x and (x[0] >> 1) & 0x3F == 33)
    f = st.hevc_sps_fields(sps)
    ps = collections.Counter()
    seq = []
    for _t, _k, d in sorted(pk, key=lambda x: x[0]):
        for x in st.split_nals(d, n):
            if x and (x[0] >> 1) & 0x3F == 39:
                p = hevc_pic_struct(x)
                if p is not None:
                    ps[p] += 1
                    seq.append(p)
    prog, inter = hevc_ptl_scan(sps)
    form = "progressive"
    if f.get("field_seq"):
        form = "field pictures (field_seq_flag 1)"
    elif any(p in HEVC_FRAME_IL or p in HEVC_FIELD for p in ps):
        form = "frame pictures, pic_struct says interlaced"
    elif inter and not prog:
        form = "flag only (PTL interlaced_source, no field syntax)"
    return {"form": form, "field_seq": f.get("field_seq"), "ffip": f.get("frame_field_info"), "ptl_prog_inter": (prog, inter),
            "sps_h": f["height"], "sps_w": f["width"], "conf_win": f["conf_win"], "pic_struct": dict(ps.most_common(5)),
            "ps_seq": seq[:8], "pics_per_s": rate(pk)}


def h264_form(m, vt, pk) -> dict:
    cp = st.parse_cp(vt["codec"], vt["private"])
    sps = next(x for x in cp["nals"] if x and x[0] & 0x1F == 7)
    i = st.h264_sps_info(sps)
    fn_bits, seq = i.get("fn_bits"), []
    if fn_bits and not i.get("frame_mbs_only", 1):
        for _t, _k, d in pk:
            for x in st.split_nals(d, cp["nal_len"]):
                if x and x[0] & 0x1F in (1, 5):
                    r = st.Bits(st._rbsp(x))
                    if r.ue() == 0:  # first_mb_in_slice: the first slice of a picture
                        r.ue()
                        r.ue()
                        r.u(fn_bits)
                        fp = r.u(1)
                        seq.append((fp, r.u(1) if fp else 0))
    cnt = collections.Counter("frame" if not fp else "bottom field" if b else "top field" for fp, b in seq)
    fmo = i.get("frame_mbs_only", 1)
    if fmo:
        form = "progressive coding (frame_mbs_only 1)"
    elif i.get("mbaff") and cnt.get("frame") and not (cnt["top field"] + cnt["bottom field"]):
        form = "MBAFF frames"
    elif cnt.get("frame") and (cnt["top field"] + cnt["bottom field"]):
        form = "PAFF + MBAFF/frame mix" if i.get("mbaff") else "PAFF mix of field and frame pictures"
    elif cnt.get("top field") or cnt.get("bottom field"):
        form = "field pictures only"
    else:
        form = "interlaced SPS, frame pictures (mbaff %s)" % i.get("mbaff")
    first = [("T" if not b else "B") for fp, b in seq if fp][:1]
    return {"form": form, "frame_mbs_only": fmo, "mbaff": i.get("mbaff"), "pics": dict(cnt), "first_field": first,
            "ps_seq": ["%d%d" % x for x in seq[:8]], "pics_per_s": rate(pk)}


def probe(path) -> dict:
    m = st.MkvLayout(path)
    try:
        vt = m.tracks[m.vtrack]
        pk = packets(m)
        fn = hevc_form if vt["codec"] == "V_MPEGH/ISO/HEVC" else h264_form
        return {"codec": vt["codec"], "w": vt["w"], "h": vt["h"], **fn(m, vt, pk)}
    finally:
        m.f.close()
