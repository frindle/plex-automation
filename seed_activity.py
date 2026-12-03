"""Per-torrent upload history and a safe-to-remove verdict for the Deluge set. Pure logic plus JSON state I/O
(like deluge_trim.py); arr-webhook.py fetches the torrents, calls these, and serves the report.

Why: a bulk cleanup once removed torrents that were still uploading daily. The private tracker's hit-and-run minimum is
14 days of seeding (arr-webhook TL_HNR_DAYS); the SEED_DAYS floor (21) is a deliberate margin over it, so
"safe to remove" here means: past the seed floor AND idle (no upload for active_days). Between the tracker
minimum and the floor a torrent is `review` (flagged, never removable).

Only counts, hashes, an allowlisted label and a tracker class (tl / other) ever leave this module: no names, paths
or tracker hosts."""
import json
import logging
import os

import deluge_trim

log = logging.getLogger('seed_activity')

DAY = 86400
GB = 1024 ** 3

VERDICTS = ('keep-label', 'unfinished', 'seed-floor', 'review', 'active', 'unknown', 'safe')
LOG_LABELS = ('radarr', 'sonarr', 'radarr-upgrade', 'sonarr-upgrade', 'library-seed', 'adult')
OTHER_LABEL = '<other>'
DEFAULT_KEEP_LABELS = ('adult',)
DEFAULT_TL_MATCH = ('torrentleech', 'tleech')


def _csv(raw, default):
    if raw is None:
        return tuple(default)
    return tuple(x.strip().lower() for x in raw.split(',') if x.strip())


def _csv_plus(raw, default):
    """The env list adds to the defaults, never replaces them."""
    out = list(default)
    for x in _csv(raw, ()):
        if x not in out:
            out.append(x)
    return tuple(out)


def make_cfg(seed_days, active_days, env=None, hnr_days=14):
    """Config dict for classify/report. Keep-labels and tracker match strings come from the environment."""
    env = os.environ if env is None else env
    return {
        'seed_days': seed_days,
        'hnr_days': min(hnr_days, seed_days),
        'active_days': active_days,
        'keep_labels': _csv_plus(env.get('SEED_ACTIVITY_KEEP_LABELS'), DEFAULT_KEEP_LABELS),
        'tl_match': _csv(env.get('SEED_ACTIVITY_TL_MATCH'), DEFAULT_TL_MATCH),
    }


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


# ── state ────────────────────────────────────────────────────────────────────

def load_state(path):
    """Saved state, or a fresh one when the file is missing or unreadable (a warning, never the contents)."""
    try:
        with open(path) as f:
            state = json.load(f)
        if isinstance(state, dict) and isinstance(state.get('hashes'), dict):
            return state
        log.warning('seed activity state has an unexpected shape; starting fresh')
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        log.warning('seed activity state unreadable; starting fresh')
    return {'hashes': {}}


def save_state(path, state):
    """Atomic write (tmp + replace), mode 600."""
    _write_json(path, state)


def _write_json(path, obj):
    tmp = f'{path}.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(obj, f, separators=(',', ':'))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def save_report(path, report):
    _write_json(path, report)


def _valid_samples(entry):
    out = []
    for s in (entry or {}).get('s') or []:
        if isinstance(s, (list, tuple)) and len(s) == 2 and _num(s[0]) is not None and _num(s[1]) is not None:
            out.append([s[0], s[1]])
    return sorted(out)


def snapshot(state, torrents, now, min_gap_s=72000, history_days=45):
    """Record [now, total_uploaded] per torrent, at most one sample per min_gap_s. Samples older than history_days
    are pruned, except the newest one at or before the history window start (so a delta over any window up to
    history_days stays computable). Hashes that left Deluge are dropped once their newest sample ages out. A total
    that went down (torrent re-added) restarts that hash's history. Returns the new state."""
    old = (state or {}).get('hashes') or {}
    cutoff = now - history_days * DAY
    hashes = {}
    for h, entry in old.items():
        samples = _valid_samples(entry)
        if h not in torrents and (not samples or samples[-1][0] < cutoff):
            continue
        hashes[h] = samples
    for h, t in (torrents or {}).items():
        total = _num((t or {}).get('total_uploaded'))
        samples = hashes.get(h, [])
        if total is not None:
            if samples and total < samples[-1][1]:
                samples = []
            if not samples or now - samples[-1][0] >= min_gap_s:
                samples = samples + [[now, total]]
        hashes[h] = samples
    out = {}
    for h, samples in hashes.items():
        inside = [s for s in samples if s[0] >= cutoff]
        before = [s for s in samples if s[0] < cutoff]
        out[h] = {'s': (before[-1:] + inside)}
    return {'hashes': out}


def uploaded_since(samples, now, days, current):
    """(bytes uploaded in the last `days`, partial). Current total minus the newest sample at or before now-days;
    when history does not reach back that far, the oldest sample is used and partial is True."""
    cur = _num(current)
    samples = [s for s in (samples or []) if _num(s[0]) is not None and _num(s[1]) is not None]
    if cur is None or not samples:
        return 0, True
    start = now - days * DAY
    anchors = [s for s in samples if s[0] <= start]
    if anchors:
        return max(0, cur - anchors[-1][1]), False
    return max(0, cur - samples[0][1]), True


# ── verdicts ─────────────────────────────────────────────────────────────────

def tracker_class(t, cfg):
    """'tl' for the private tracker, else 'other'. The host itself is never returned."""
    host = str((t or {}).get('tracker_host') or '').lower()
    return 'tl' if host and any(m in host for m in cfg.get('tl_match', DEFAULT_TL_MATCH)) else 'other'


def log_label(label):
    """The label when it is on the log allowlist, else '<other>' (an empty label counts as other)."""
    lab = str(label or '').strip().lower()
    return lab if lab in LOG_LABELS else OTHER_LABEL


def classify(t, hist, now, cfg):
    """(verdict, reason) for one torrent, checked in order: keep-label, unfinished, seed-floor, active, unknown,
    safe. hist (the hash's samples) is accepted for symmetry with the report; the verdict uses Deluge's own
    time_since_upload, which libtorrent keeps across restarts."""
    label = str(t.get('label') or '').strip().lower()
    if label and label in cfg.get('keep_labels', DEFAULT_KEEP_LABELS):
        return 'keep-label', 'label is on the never-remove list'
    progress = _num(t.get('progress'))
    if t.get('is_finished') is not True or (progress is not None and progress < 100):
        return 'unfinished', 'not finished'
    seed_days = cfg.get('seed_days', 21)
    hnr_days = cfg.get('hnr_days', min(14, seed_days))
    st = _num(t.get('seeding_time'))
    if st is None or st < hnr_days * DAY:
        return 'seed-floor', 'seed time unknown' if st is None else f'seeded {round(st / DAY, 1)}d < {hnr_days}d'
    if st < seed_days * DAY:
        return 'review', (f'seeded {round(st / DAY, 1)}d: past the {hnr_days}d tracker minimum, '
                          f'not removable until {seed_days}d')
    active_days = cfg.get('active_days', 14)
    # -1 means never uploaded only when total_uploaded is 0 too (deluge_trim.idle_seconds); else unknown.
    idle = deluge_trim.idle_seconds(t)
    if active_days > 0 and idle is not None and idle < active_days * DAY:
        return 'active', f'uploaded {round(idle / DAY, 1)}d ago (< {active_days}d)'
    if idle is None:
        return 'unknown', 'time since upload unknown'
    if idle == float('inf'):
        return 'safe', f'past the {seed_days}d floor and never uploaded'
    return 'safe', f'past the {seed_days}d floor and idle {round(idle / DAY, 1)}d'


def report(state, torrents, now, cfg):
    """Counts plus per-hash rows. No names, paths or hosts."""
    hashes = (state or {}).get('hashes') or {}
    counts = {v: 0 for v in VERDICTS}
    by_tracker = {v: {'tl': 0, 'other': 0} for v in VERDICTS}
    by_label = {}
    up = {7: 0, 30: 0}
    partial_n = {7: 0, 30: 0}
    oldest = min((s[0] for e in hashes.values() for s in _valid_samples(e)), default=None)
    rows = []
    for h, t in sorted((torrents or {}).items()):
        t = t or {}
        samples = _valid_samples(hashes.get(h))
        verdict, reason = classify(t, samples, now, cfg)
        cls = tracker_class(t, cfg)
        label = log_label(t.get('label'))
        counts[verdict] += 1
        by_tracker[verdict][cls] += 1
        by_label[label] = by_label.get(label, 0) + 1
        cur = t.get('total_uploaded')
        gb = {}
        for d in (7, 30):
            b, p = uploaded_since(samples, now, d, cur)
            up[d] += b
            partial_n[d] += 1 if p else 0
            gb[d] = round(b / GB, 3)
        st = _num(t.get('seeding_time'))
        tsu = _num(t.get('time_since_upload'))
        rows.append({
            'hash': h, 'label': label, 'tracker': cls, 'verdict': verdict, 'reason': reason,
            'seeded_days': None if st is None else round(st / DAY, 1),
            'days_since_upload': None if tsu is None or tsu < 0 else round(tsu / DAY, 1),
            'uploaded_gb_7d': gb[7], 'uploaded_gb_30d': gb[30],
        })
    return {
        'generated_at': int(now),
        'total': len(rows),
        'counts': counts,
        'by_tracker': by_tracker,
        'by_label': by_label,
        'uploaded_gb': {'d7': round(up[7] / GB, 2), 'd30': round(up[30] / GB, 2),
                        'd7_partial': oldest is None or oldest > now - 7 * DAY,
                        'd30_partial': oldest is None or oldest > now - 30 * DAY,
                        'd7_partial_count': partial_n[7], 'd30_partial_count': partial_n[30]},
        'rows': rows,
    }


def summary_line(rep):
    """One counts-only log line for a report."""
    parts = [f"{v}={rep['counts'][v]}({rep['by_tracker'][v]['tl']}tl/{rep['by_tracker'][v]['other']}other)"
             for v in VERDICTS]
    up = rep['uploaded_gb']
    return (f"seed activity: {rep['total']} torrents; " + ' '.join(parts)
            + f" ; uploaded 7d={up['d7']}GB{'*' if up['d7_partial'] else ''}"
              f" 30d={up['d30']}GB{'*' if up['d30_partial'] else ''}")


def counts_only(rep, detail=False):
    """The report without the per-hash rows unless detail."""
    if detail:
        return dict(rep)
    return {k: v for k, v in rep.items() if k != 'rows'}
