import collections
import functools
import glob
import os
import posixpath
import re
import stat
import json as _json
import time
import logging
import threading
import traceback
import requests
from datetime import datetime, timedelta, timezone
from flask import Flask, request, jsonify

from media_share import _require_auth, share_bp, init_db as init_share_db
import app_auth
import episode_retention
import rar_extract
import torrent_breakdown
import move_list
import tiering_gate
import library_audit
import downloads_audit
import abandoned_audit
from html import escape as _html_escape
import arr_health
import deluge_trim
import seed_activity
import plex_digest
import needs_you
import stuck_plan
import glacier_hold
import sab_hold
import watch_hold
import speed_cap  # noqa: F401 -- the only sanctioned per-torrent speed-cap writer (see test_no_speed_limit_tampering)

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger(__name__)

# ── Activity log (review digest) ─────────────────────────────────────────────
# Persistent record of every consequential action the automation takes, so
# the user can review what happened at /digest whenever they're ready
# (instead of a push notification they have to deal with immediately).
ACTIVITY_LOG = os.environ.get('ACTIVITY_LOG', '/data/activity-log.jsonl')
DIGEST_STATE = os.environ.get('DIGEST_STATE', '/data/digest-state.json')
NEEDS_YOU_STATE = os.path.join(os.path.dirname(DIGEST_STATE) or '.', 'needs-you.json')

def record_activity(category, summary):
    try:
        with open(ACTIVITY_LOG, 'a') as f:
            f.write(_json.dumps({
                'ts': datetime.now().isoformat(timespec='seconds'),
                'category': category,
                'summary': summary,
            }) + '\n')
    except OSError as e:
        log.debug(f'activity log write failed: {type(e).__name__}')

# ── LLM advisor (env-gated: LLM_DECISIONS=off|shadow|enforce, default off; LLM_MODE_<KIND> per kind) ──
# llm_advisor.advise() returns rules_action untouched when off. A missing or
# broken module must never break startup, so the import is guarded.
try:
    import llm_advisor
except Exception:  # noqa: BLE001
    llm_advisor = None
try:
    import llm_decide
except Exception:  # noqa: BLE001
    llm_decide = None
LLM_DECISIONS_LOG = os.environ.get('LLM_DECISIONS_LOG', '/data/llm_decisions.jsonl')


def _llm_record(category, info):
    """record= callback for advise(): the /digest page needs a string summary."""
    info = info if isinstance(info, dict) else {}
    if category == 'llm-escalation':
        record_activity(category, f"{info.get('kind')} ({info.get('mode')}): escalated to {info.get('layer')} "
                                  f"({info.get('reason')})")
        return
    record_activity(category, f"{info.get('kind')} ({info.get('mode')}): "
                              f"rules={info.get('rules_action')} llm={info.get('llm_action')}")


def _llm_advise(kind, facts, rules_action, info=None):
    """Ask the advisor; a missing module, an exception or a non-string answer returns rules_action.
    `info` (dict) receives pending/layer/pending_min when the caller cares about a pending decision."""
    if llm_advisor is None:
        return rules_action
    try:
        action = llm_advisor.advise(kind, facts, rules_action, record=_llm_record, info=info)
    except Exception as e:  # noqa: BLE001
        log.warning(f'[llm] advise({kind}) failed: {type(e).__name__}')
        return rules_action
    return action if isinstance(action, str) else rules_action


LLM_LATE_POLL_S = 60.0


def _late_gate(source, download_id, title, facts, rules_action, upgrade_label, poll_s=None):
    """Upgrade-gate decision that was pending when the grab arrived. The rules action was applied already; this
    thread retries the chain until it answers, then applies a late reject/throttle (enforce) or just logs (shadow).
    A restart drops the thread; startup clears the pending entries and the rules action stands."""
    poll = LLM_LATE_POLL_S if poll_s is None else poll_s
    try:
        for _ in range(int(24 * 3600 / max(poll, 1)) + 1):
            time.sleep(poll)
            info = {}
            action = _llm_advise('upgrade_gate', facts, rules_action, info)
            if info.get('pending'):
                continue
            if _llm_mode('upgrade_gate') != 'enforce' or action == rules_action:
                return
            if action == 'reject':
                log.warning(f"{source}: late LLM reject of upgrade grab {download_id}")
                deluge_login()
                remove_torrent(download_id, remove_data=True, quiet_names=True)
                record_activity('llm-reject-late', f'{source}: upgrade grab {download_id} rejected late by LLM advisor')
            elif action == 'throttle' and rules_action == 'allow':
                deluge_login()
                ensure_label_exists_named(upgrade_label)
                set_torrent_label(download_id, upgrade_label)
                session.post(f'{DELUGE_URL}/json',
                             json={'method': 'core.queue_bottom', 'params': [[download_id]], 'id': 11}, timeout=10)
                record_activity('llm-throttle-late', f'{source}: upgrade grab {download_id} throttled late by LLM advisor')
                _cap_new_upgrade_grab(source, download_id)      # it just joined the lane: same cap as at grab time
            return
    except Exception as e:  # noqa: BLE001
        log.error(f"{source}: late LLM gate failed: {type(e).__name__}")


def _llm_tags(name):
    """Release-name markers for advisor facts: codec, hdr, dv, web, group (no API calls)."""
    n = '.' + re.sub(r'[\s_\-\[\]()]+', '.', (name or '').lower()) + '.'
    dv = any(t in n for t in ('.dv.', '.dovi.', '.dolby.vision.'))
    codec = next((c for c in ('x265', 'hevc', 'h265', 'h.265', 'av1', 'x264', 'h264', 'h.264', 'avc')
                  if '.' + c + '.' in n), None)
    m = re.search(r'-([A-Za-z0-9]+)(?:\.[A-Za-z0-9]{2,4})?$', (name or '').strip())
    return {'codec': codec, 'dv': dv,
            'hdr': dv or any(t in n for t in ('.hdr.', '.hdr10.', '.hdr10+.')),
            'web': any(t in n for t in ('.web.', '.webdl.', '.webrip.')),
            'group': m.group(1) if m else None,
            'channels': _audio_channels(n)}


_AUDIO_CH = re.compile(r'(?:ddp|dd\+|dd|eac3|ac3|aac|truehd|atmos|dts|ma|hd|x|flac|opus|lpcm|pcm)\.?([1-9])\.([01])(?!\d)')
_ANY_CH = re.compile(r'(?<!\d)([1-7])\.([01])(?!\d)')


def _audio_channels(n):
    """Audio channels from a normalised release name ('.ddp5.1.', '.aac.2.0.'), as 5.1 / 2.0; Atmos alone means
    at least 5.1. None when the name does not say."""
    hits = [int(a) + int(b) / 10 for a, b in _AUDIO_CH.findall(n)] or \
           [int(a) + int(b) / 10 for a, b in _ANY_CH.findall(n)]
    if '.atmos.' in n:
        hits.append(5.1)
    return max(hits) if hits else None


def _llm_mode(kind=None):
    """off|shadow|enforce: LLM_DECISIONS, or for a kind its LLM_MODE_<KIND> override (llm_advisor.kind_mode)."""
    if llm_advisor is not None:
        return llm_advisor.kind_mode(kind)
    mode = (os.environ.get('LLM_DECISIONS', 'off') or '').strip().lower()
    return mode if mode in ('shadow', 'enforce') else 'off'


_LLM_SHADOW_LOCKS = {}
_LLM_SHADOW_GUARD = threading.Lock()


def _run_llm_shadow(name, fn):
    """Run a log-only batch of model questions on a daemon thread, so a cold or slow model (up to the 240 s
    cold-load timeout per question) never holds up the rules pass that queued them. One batch per name at a
    time: while the last one is still asking, a new batch is dropped (the next run queues it again)."""
    with _LLM_SHADOW_GUARD:
        lock = _LLM_SHADOW_LOCKS.setdefault(name, threading.Lock())
    if not lock.acquire(blocking=False):
        log.info(f'[llm] {name}: previous batch still asking, this one skipped')
        return None

    def run():
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            log.warning(f'[llm] {name} batch failed: {e}')
        finally:
            lock.release()
    t = threading.Thread(target=run, name=f'llm-{name}', daemon=True)
    t.start()
    return t


LLM_SEEDERS_POLLS = 4
LLM_SEEDERS_POLL_S = 3.0


def _flag_bits(raw, flag_map):
    """IndexerFlags as an int from an int, a list of names/ints, or a comma string. None when absent."""
    if raw is None or isinstance(raw, bool) or raw in ('', []):
        return None
    if isinstance(raw, int):
        return raw
    bits = 0
    for tok in (raw if isinstance(raw, (list, tuple)) else str(raw).split(',')):
        if isinstance(tok, int) and not isinstance(tok, bool):
            bits |= tok
            continue
        t = str(tok).strip().lower()
        if t.isdigit():
            bits |= int(t)
        elif t:
            bits |= flag_map.get(t) or flag_map.get(t[2:] if t.startswith('g_') else 'g_' + t) or 0
    return bits


def _freeleech(bits, flag_map):
    """'full', 'partial', 'no', or None when the flags are unknown."""
    if bits is None:
        return None
    full = flag_map.get('g_freeleech') or flag_map.get('freeleech') or 0
    partial = 0
    for name in ('halfleech', 'freeleech75', 'freeleech25'):
        partial |= flag_map.get('g_' + name) or flag_map.get(name) or 0
    if bits & full:
        return 'full'
    if bits & partial:
        return 'partial'
    return 'no'


def _grab_freeleech(source, data, download_id):
    """Freeleech status of a grab: the payload's release.indexerFlags, else the grab history's. None if unknown."""
    flag_map = _SONARR_INDEXER_FLAGS if source == 'Sonarr' else _RADARR_INDEXER_FLAGS
    bits = _flag_bits((data.get('release') or {}).get('indexerFlags'), flag_map)
    if bits is None:
        url, key = (SONARR_URL, SONARR_API_KEY) if source == 'Sonarr' else (RADARR_URL, RADARR_API_KEY)
        try:
            r = requests.get(
                f'{url}/api/v3/history',
                headers={'X-Api-Key': key},
                params={'downloadId': download_id, 'eventType': 1, 'pageSize': 10,
                        'sortKey': 'date', 'sortDirection': 'descending'},
                timeout=10,
            )
            r.raise_for_status()
            records = (r.json() or {}).get('records') or []
            if records:
                newest = max(records, key=lambda x: x.get('date') or '')
                bits = _flag_bits((newest.get('data') or {}).get('indexerFlags'), flag_map)
                if bits is None:
                    bits = 0  # a grab record with no flags is a plain release
        except Exception as e:  # noqa: BLE001
            log.info(f'{source}: indexerFlags lookup failed for {download_id}: {type(e).__name__}')
    return _freeleech(bits, flag_map)


def _sonarr_pack_files(series_id, ep_ids):
    """Distinct existing files of a season pack's episodes, plus how many of the episodes have one."""
    hdr = {'X-Api-Key': SONARR_API_KEY}
    r = requests.get(f'{SONARR_URL}/api/v3/episode', headers=hdr, params={'seriesId': series_id}, timeout=15)
    r.raise_for_status()
    file_of = {e.get('id'): e.get('episodeFileId') for e in (r.json() or []) if isinstance(e, dict)}
    fids = [file_of.get(i) for i in ep_ids]
    fids = [f for f in fids if f]
    if not fids:
        return [], 0
    r = requests.get(f'{SONARR_URL}/api/v3/episodefile', headers=hdr, params={'seriesId': series_id}, timeout=15)
    r.raise_for_status()
    by_id = {f.get('id'): f for f in (r.json() or []) if isinstance(f, dict)}
    return [by_id[f] for f in dict.fromkeys(fids) if f in by_id], len(fids)


def _existing_file_facts(source, data):
    """Quality, size, group, HDR, audio and video codec of the file an upgrade would replace. {} on any error.
    For a Sonarr season pack the size is the total of the distinct existing files of its episodes, since the
    pack's size_gb covers every episode; the other facts come from the largest of those files."""
    try:
        if source == 'Sonarr':
            eps = [e for e in (data.get('episodes') or []) if isinstance(e, dict) and e.get('id')]
            series_id = (data.get('series') or {}).get('id')
            if len(eps) > 1 and series_id:
                files, with_file = _sonarr_pack_files(series_id, [e['id'] for e in eps])
                if not files:
                    return {}
                out = _file_facts(max(files, key=lambda x: x.get('size') or 0))
                sizes = [f.get('size') for f in files]
                total = sum(s for s in sizes if isinstance(s, (int, float)) and s > 0)
                out['existing_size_gb'] = round(total / (1024 ** 3), 2) if total > 0 else None
                out['episodes'] = len(eps)
                out['episodes_with_file'] = with_file
                return out
            ep_id = eps[0]['id'] if eps else None
            if not ep_id:
                return {}
            hdr = {'X-Api-Key': SONARR_API_KEY}
            r = requests.get(f'{SONARR_URL}/api/v3/episode/{ep_id}', headers=hdr, timeout=10)
            r.raise_for_status()
            fid = (r.json() or {}).get('episodeFileId')
            if not fid:
                return {}
            r = requests.get(f'{SONARR_URL}/api/v3/episodefile/{fid}', headers=hdr, timeout=10)
            r.raise_for_status()
            f = r.json() or {}
        else:
            mid = (data.get('movie') or {}).get('id')
            if not mid:
                return {}
            r = requests.get(f'{RADARR_URL}/api/v3/moviefile', headers={'X-Api-Key': RADARR_API_KEY},
                             params={'movieId': mid}, timeout=10)
            r.raise_for_status()
            files = r.json() or []
            if not files:
                return {}
            f = max(files, key=lambda x: x.get('size') or 0)
        if not isinstance(f, dict):
            return {}
        return _file_facts(f)
    except Exception as e:  # noqa: BLE001
        log.info(f'{source}: existing-file lookup failed: {type(e).__name__}')
        return {}


def _file_facts(f):
    size = f.get('size')
    mi = f.get('mediaInfo') or {}
    return {
        'existing_quality': ((f.get('quality') or {}).get('quality') or {}).get('name'),
        'existing_size_gb': round(size / (1024 ** 3), 2) if isinstance(size, (int, float)) and size > 0 else None,
        'existing_group': f.get('releaseGroup') or None,
        'existing_hdr': mi.get('videoDynamicRangeType') or None,
        'existing_audio': mi.get('audioCodec') or None,
        'existing_codec': mi.get('videoCodec') or None,
        'existing_audio_channels': mi.get('audioChannels') or None,
    }


def _grab_seeders(download_id, polls=None, poll_s=None):
    """Swarm seeders for a fresh grab from Deluge's total_seeds, polled briefly while the tracker scrapes.
    libtorrent reports -1 until it knows, so a negative or missing count is None (unknown), never 0."""
    polls = LLM_SEEDERS_POLLS if polls is None else polls
    poll_s = LLM_SEEDERS_POLL_S if poll_s is None else poll_s
    try:
        deluge_login()
        for i in range(max(polls, 1)):
            if i:
                time.sleep(poll_s)
            res = session.post(
                f'{DELUGE_URL}/json',
                json={'method': 'core.get_torrent_status', 'params': [download_id, ['total_seeds']], 'id': 94},
                timeout=10,
            ).json().get('result') or {}
            n = res.get('total_seeds')
            if isinstance(n, int) and not isinstance(n, bool) and n >= 0:
                return n
    except Exception as e:  # noqa: BLE001
        log.info(f'seeders lookup failed for {download_id}: {type(e).__name__}')
    return None


def _grab_total_size_gb(download_id, polls=None, poll_s=None):
    """Size of a fresh grab from Deluge's total_size, for when the *arr reports none. Sonarr sends size 0 for
    some releases, and a magnet has no size until its metadata arrives, so 0 or missing is None (unknown)."""
    polls = LLM_SEEDERS_POLLS if polls is None else polls
    poll_s = LLM_SEEDERS_POLL_S if poll_s is None else poll_s
    try:
        deluge_login()
        for i in range(max(polls, 1)):
            if i:
                time.sleep(poll_s)
            res = session.post(
                f'{DELUGE_URL}/json',
                json={'method': 'core.get_torrent_status', 'params': [download_id, ['total_size']], 'id': 95},
                timeout=10,
            ).json().get('result') or {}
            n = res.get('total_size')
            if isinstance(n, (int, float)) and not isinstance(n, bool) and n > 0:
                return round(n / (1024 ** 3), 2)
    except Exception as e:  # noqa: BLE001
        log.info(f'size lookup failed for {download_id}: {type(e).__name__}')
    return None


def _upgrade_gate_extra(source, data, download_id, facts=None, existing=None):
    """Facts the gate needs beyond the release name: what it replaces, freeleech, seeders, and, only for an SDR
    candidate with 5.1 audio replacing an HDR file without it, whether an HDR release with 5.1 is available.
    existing: the replaced file's facts when the caller already read them."""
    extra = dict(existing) if existing is not None else _existing_file_facts(source, data)
    extra['freeleech'] = _grab_freeleech(source, data, download_id)
    extra['seeders'] = _grab_seeders(download_id)
    if facts is not None and llm_decide is not None:
        try:
            if llm_decide.sdr_surround_exception_possible(dict(facts, **extra)):
                extra['hdr_surround_available'] = _hdr_surround_available(source, data, facts.get('quality'))
        except Exception as e:  # noqa: BLE001
            log.info(f'{source}: HDR 5.1 lookup skipped: {type(e).__name__}')
    return extra


HEVC_SHRINK_VETO = os.environ.get('HEVC_SHRINK_VETO', '1').strip().lower() not in ('0', 'false', 'no', 'off')


def _hevc_shrink_veto(source, data, download_id, facts, torrent):
    """Whatever the LLM mode: an HEVC or AV1 upgrade whose picture, in x264 terms, is noticeably smaller than the
    x264 file it replaces (llm_decide.hevc_shrinks_picture, the offload swap's rule) is dropped from the *arr
    queue with blocklist, so the *arr keeps its file and a later search picks another release. 2026-11: x265 rips a quarter
    the size of the WEB-DLs they replaced scored as upgrades, and Plex kept serving the deleted, bigger copy.
    Returns (dropped, the replaced file's facts or None when not read)."""
    if llm_decide is None or not HEVC_SHRINK_VETO or llm_decide._codec_family(facts.get('codec')) not in ('x265', 'AV1'):
        return False, None
    existing = _existing_file_facts(source, data)
    both = dict(facts, **existing)
    if not llm_decide.hevc_shrinks_picture(both):
        return False, existing
    ratio = llm_decide._size_ratio(both) or 0
    log.warning(f'{source}: upgrade grab {download_id} is HEVC at {ratio:.2f}x the size of the x264 file it '
                'replaces (a noticeably smaller picture); dropping it with blocklist')
    if torrent:
        try:   # stop it downloading while the *arr queue record is looked up
            deluge_login()
            session.post(f'{DELUGE_URL}/json', json={'method': 'core.pause_torrent', 'params': [[download_id]],
                                                     'id': 64}, timeout=10)
        except Exception as e:  # noqa: BLE001
            log.warning(f'{source}: pausing {download_id} failed: {type(e).__name__}')
    dropped = _arr_queue_drop(source, download_id, remove_from_client=True, blocklist=True)
    if not dropped and torrent:
        try:   # no queue record: remove it like an advisor reject (not blocklisted)
            remove_torrent(download_id, remove_data=True, quiet_names=True)
            dropped = True
        except Exception as e:  # noqa: BLE001
            log.error(f'{source}: removing {download_id} failed: {type(e).__name__}')
    record_activity('hevc-shrink', f'{source}: upgrade grab {download_id} is HEVC at {ratio:.2f}x the existing '
                    'x264 size (a noticeably smaller picture): ' + ('dropped' if dropped else 'drop failed, left as is'))
    return dropped, existing


HDR_SURROUND_SEARCH_TIMEOUT_S = 180
# Rejections that only say the release is no upgrade over what is on disk or in the queue: it still exists.
_SOFT_REJECTION = re.compile(r'existing file|cutoff|upgrade|queue|history|equal or higher', re.I)


def _hdr_surround_available(source, data, candidate_quality):
    """Is there an HDR release with 5.1+ audio (not WEB DV, enough seeders, at least the candidate's resolution)?
    Asks the *arr's release search for this movie / episode / season. True, False, or None when the search
    fails."""
    try:
        if source == 'Sonarr':
            eps = [e for e in (data.get('episodes') or []) if isinstance(e, dict) and e.get('id')]
            series_id = (data.get('series') or {}).get('id')
            if len(eps) > 1 and series_id and eps[0].get('seasonNumber') is not None:
                params = {'seriesId': series_id, 'seasonNumber': eps[0]['seasonNumber']}
            elif eps:
                params = {'episodeId': eps[0]['id']}
            else:
                return None
            url, key = f'{SONARR_URL}/api/v3/release', SONARR_API_KEY
        else:
            mid = (data.get('movie') or {}).get('id')
            if not mid:
                return None
            url, key, params = f'{RADARR_URL}/api/v3/release', RADARR_API_KEY, {'movieId': mid}
        r = requests.get(url, headers={'X-Api-Key': key}, params=params, timeout=HDR_SURROUND_SEARCH_TIMEOUT_S)
        r.raise_for_status()
        releases = r.json() or []
    except Exception as e:  # noqa: BLE001
        log.info(f'{source}: HDR 5.1 release search failed: {type(e).__name__}')
        return None
    want = llm_decide._res(candidate_quality) or 0
    for rel in releases:
        if not isinstance(rel, dict):
            continue
        quality = ((rel.get('quality') or {}).get('quality') or {}).get('name')
        tags = _llm_tags(rel.get('title') or '')
        if not tags['hdr'] or (tags['dv'] and tags['web']):
            continue
        if (tags['channels'] or 0) < llm_decide.SURROUND_CHANNELS:
            continue
        if (llm_decide._res(quality) or 0) < want:
            continue
        seeders = rel.get('seeders')
        if not isinstance(seeders, int) or seeders < llm_decide.MIN_SEEDERS:
            continue
        hard = [x for x in (rel.get('rejections') or []) if not _SOFT_REJECTION.search(str(x))]
        if hard:
            continue
        return True
    return False

ACTIVITY_LOG_RETENTION_DAYS = int(os.environ.get('ACTIVITY_LOG_RETENTION_DAYS', '7'))

def trim_activity_log(retention_days=ACTIVITY_LOG_RETENTION_DAYS):
    """Drop entries older than retention_days, keeping the file bounded
    while still covering things like tracker Hit & Run windows (typically
    7 days) that need real evidence to diagnose after the fact. Rewrites
    the whole file rather than trimming in place -- this log is written to
    frequently but read/trimmed only once a day, so a full rewrite here is
    cheap relative to append cost on every real event."""
    cutoff = (datetime.now() - timedelta(days=retention_days)).isoformat(timespec='seconds')
    try:
        with open(ACTIVITY_LOG) as f:
            lines = f.readlines()
    except OSError:
        return 0
    kept = []
    dropped = 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            e = _json.loads(line)
        except ValueError:
            kept.append(line)  # don't silently discard unparseable lines
            continue
        if e.get('ts', '') < cutoff:
            dropped += 1
        else:
            kept.append(line)
    if dropped:
        try:
            with open(ACTIVITY_LOG, 'w') as f:
                f.write('\n'.join(kept) + ('\n' if kept else ''))
            log.info(f'[activity-log] trimmed {dropped} entries older than {retention_days}d')
        except OSError as e:
            log.warning(f'[activity-log] trim write failed: {e}')
            return 0
    return dropped

def activity_log_trim_scheduler():
    time.sleep(300)  # let the app finish booting first
    while True:
        try:
            trim_activity_log()
        except Exception as e:
            log.error(f'[activity-log] trim failed: {e}')
        time.sleep(86400)

# ── Torrent-removal audit log ────────────────────────────────────────────────
# Append-only JSON lines, one per torrent removed from Deluge, so a torrent
# that vanishes can be traced to the code path that removed it. Rotated
# weekly; the 4 newest rotated files (REMOVAL_LOG.<first-entry-timestamp>) are kept.
REMOVAL_LOG = os.environ.get('REMOVAL_LOG', '/data/removal-audit.jsonl')
REMOVAL_LOG_ROTATE_DAYS = 7
REMOVAL_LOG_KEEP = 4
REMOVAL_LOG_MAX_BYTES = 5 * 1024 * 1024

def _rotate_removal_log(now=None):
    try:
        if now is None:
            now = datetime.now()
        path = REMOVAL_LOG
        with open(path) as f:
            first_line = f.readline().strip()
        if not first_line:
            return
        entry = _json.loads(first_line)
        start = datetime.fromisoformat(entry['ts'])
        size = os.path.getsize(path)
        if (now - start) >= timedelta(days=REMOVAL_LOG_ROTATE_DAYS) or size > REMOVAL_LOG_MAX_BYTES:
            tag = start.strftime('%Y%m%dT%H%M%S')
            target = f'{path}.{tag}'
            os.replace(path, target)
        for old in sorted(glob.glob(REMOVAL_LOG + '.*'), reverse=True)[REMOVAL_LOG_KEEP:]:
            os.remove(old)
    except Exception:
        log.debug('rotation failed')

def log_removal(fn_name, torrent_hash, name=None, reason=None, extra=None):
    try:
        _rotate_removal_log()
        path = REMOVAL_LOG
        entry = {**(extra or {}), 'ts': datetime.now().isoformat(timespec='seconds'), 'fn': fn_name, 'hash': torrent_hash, 'name': name, 'reason': reason}
        with open(path, 'a') as f:
            f.write(_json.dumps(entry, default=str) + '\n')
    except Exception as e:
        log.warning(f'removal audit log write failed: {e}')

def read_removal_log(since=None, limit=100):
    rows = []
    for path in sorted(glob.glob(REMOVAL_LOG + '.*')):
        try:
            with open(path, 'r') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(_json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass
    try:
        with open(REMOVAL_LOG, 'r') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(_json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    if since is not None:
        rows = [r for r in rows if str(r.get('ts', '')) >= since]
    return rows[-limit:] if limit > 0 else []


app = Flask(__name__)
app.register_blueprint(share_bp)
app_auth.init_app(app)

_DESTRUCTIVE_GET_GUARD_PATHS = {
    '/torrent-purge', '/purge-unstarted-superseded', '/complete-orphans',
    '/incomplete-orphans', '/run-stalled-seeds', '/auto-rescue', '/run-deluge-repair',
    '/run-restore-moved', '/rar-library-scan', '/rar-pack-scan',
}

@app.before_request
def _require_post_for_mutations():
    if request.method != 'GET':
        return
    if request.path not in _DESTRUCTIVE_GET_GUARD_PATHS:
        return
    apply = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    dry_run = request.args.get('dry_run', '').lower() in ('1', 'true', 'yes')
    mutating = apply or (request.path in ('/auto-rescue', '/run-deluge-repair', '/run-restore-moved') and not dry_run)
    if mutating:
        return jsonify({'ok': False, 'error': 'mutation requires POST'}), 405

DELUGE_URL       = os.environ.get('DELUGE_URL', 'http://10.0.0.2:8112')
DELUGE_PASSWORD  = os.environ.get('DELUGE_PASSWORD', 'PASSWORDHERE')
SONARR_URL       = os.environ.get('SONARR_URL', 'http://10.0.0.8:8989')
SONARR_API_KEY   = os.environ.get('SONARR_API_KEY', '')
RADARR_URL       = os.environ.get('RADARR_URL', 'http://10.0.0.7:7878')
RADARR_API_KEY   = os.environ.get('RADARR_API_KEY', '')
SUPERSEDED_LABEL  = 'superseded'
LIBRARY_SEED_LABEL = 'library-seed'
SONARR_UPG_LABEL  = os.environ.get('SONARR_UPGRADE_LABEL', 'sonarr-upgrade')
SONARR_UPG_PRIORITY_LABEL = os.environ.get('SONARR_UPGRADE_PRIORITY_LABEL', 'sonarr-upgrade-recent')
RADARR_UPG_LABEL  = os.environ.get('RADARR_UPGRADE_LABEL', 'radarr-upgrade')
RADARR_UPG_PRIORITY_LABEL = os.environ.get('RADARR_UPGRADE_PRIORITY_LABEL', 'radarr-upgrade-recent')
SEEDING_DIR      = os.environ.get('SEEDING_DIR', '/data/Downloads/Just4Seeding')
SEED_DAYS        = int(os.environ.get('SEED_DAYS', '21'))
# The arrs' download clients whose torrents live in ANOTHER Deluge (the seedbox during
# the soft cutover), by name, comma separated. An import from one of these never has its
# new torrent in this Deluge, so every matching torrent here is the old copy.
REMOTE_DOWNLOAD_CLIENTS = {s.strip().lower() for s in
                           os.environ.get('REMOTE_DOWNLOAD_CLIENTS', 'seedbox-deluge').split(',') if s.strip()}


def from_remote_client(data):
    """True when the arr says this import came from a download client in another Deluge."""
    return (str((data or {}).get('downloadClient') or '')).strip().lower() in REMOTE_DOWNLOAD_CLIENTS
# Weekly stalled-seed review (every LABELED torrent, including
# LIBRARY_SEED_LABEL -- that's the actual intended target; unlabeled/
# unmanaged torrents are always skipped): a torrent must have seeded at
# least this many days AND uploaded less than the byte threshold since the
# previous week's check AND have more than STALL_MIN_SWARM_SEEDS other
# seeds already in the swarm (so unseeding our copy doesn't hurt
# availability) to be considered "not meaningfully seeding" and unseeded.
# This only unseeds (Deluge stops tracking it) -- the file(s) on disk are
# never deleted, since for library-seed torrents the file IS the live
# Plex media. For the "old library-seed torrents sitting around for
# months" use case, set STALL_SEED_MIN_DAYS=180 (6 months) at deploy time.
STALL_SEED_MIN_DAYS = int(os.environ.get('STALL_SEED_MIN_DAYS', '21'))
STALL_UPLOAD_THRESHOLD_BYTES = int(os.environ.get('STALL_UPLOAD_THRESHOLD_BYTES', str(10 * 1024 * 1024)))
STALL_CHECK_INTERVAL = int(os.environ.get('STALL_CHECK_INTERVAL', str(7 * 86400)))
# Swarm-safety gate: only remove a stalled torrent if the tracker reports
# MORE than this many other seeds already in the swarm. Deluge/libtorrent
# reports total_seeds == -1 when the tracker hasn't scraped yet (unknown,
# not zero) -- treated as "don't know, don't touch", never as safe to remove.
STALL_MIN_SWARM_SEEDS = int(os.environ.get('STALL_MIN_SWARM_SEEDS', '5'))
SEED_STATE_PATH = os.environ.get('SEED_STATE_PATH', '/data/seed_tracking.json')
UPGRADE_STATE_PATH = os.environ.get('UPGRADE_STATE_PATH', '/data/upgrade_batch_state.json')
# Off by default until proven safe. The manual preview endpoint
# (/run-stalled-seeds, dry-run by default) still works regardless of this
# flag — this only gates the automatic weekly background removal.
STALL_AUTOMATION_ENABLED = os.environ.get('STALL_AUTOMATION_ENABLED', 'false').lower() in ('1', 'true', 'yes')
# Upgrade-lane cap. The owner, 2026-11-15: first "cap the backlog at 30 torrents",
# then "remove the standing queue in deluge and just add an upgrade when one
# finishes". So the default is Deluge's 10 active-download slots: untouched
# upgrade torrents beyond it are dropped (anything with progress is always
# kept), and the upgrade search only fills the free slots (see
# monthly_search_scheduler). 0 turns the cap off. See deluge_trim.py.
UPGRADE_LANE_MAX = int(os.environ.get('UPGRADE_LANE_MAX', '10'))
# Seed retirement (same day: "we also need to reduce seeding torrents"). Finished
# torrents on these labels that have seeded SEED_RETIRE_DAYS, in a swarm with
# more than SEED_RETIRE_MIN_SWARM other seeds, stop seeding (download copy
# deleted only when the library verifiably holds every video). 0 days = off.
# 180 matches the owner's earlier six-month target for unseeding (STALL_SEED_MIN_DAYS).
SEED_RETIRE_DAYS = int(os.environ.get('SEED_RETIRE_DAYS', '180'))
SEED_RETIRE_MIN_SWARM = int(os.environ.get('SEED_RETIRE_MIN_SWARM', str(STALL_MIN_SWARM_SEEDS)))
SEED_RETIRE_PER_RUN = int(os.environ.get('SEED_RETIRE_PER_RUN', '100'))
SEED_RETIRE_INTERVAL = int(os.environ.get('SEED_RETIRE_INTERVAL', str(86400)))
# Last scheduled retirement run, so a container restart waits out the interval
# instead of retiring another batch 15 minutes after every start (11-15: two
# updates two hours apart retired two batches of 100).
SEED_RETIRE_STATE = os.environ.get('SEED_RETIRE_STATE', '/data/seed_retire_state.json')
SEED_RETIRE_FIRST_DELAY = 900
# Idle rule (the owner, 11-15: "can we do variable based on seeding activity?"): a
# managed torrent that has uploaded nothing for SEED_IDLE_DAYS retires once it
# has seeded SEED_IDLE_MIN_DAYS. One still uploading keeps seeding at any age
# (the owner, 11-15: "if its seeding actively i want to leave it"): with the idle
# rule on, SEED_RETIRE_DAYS only puts idle torrents past it first in line. The
# idle floor never drops below SEED_DAYS (remove_torrent would only defer it).
# 0 idle days = idle rule off (then SEED_RETIRE_DAYS alone retires by age).
SEED_IDLE_DAYS = int(os.environ.get('SEED_IDLE_DAYS', '14'))
SEED_IDLE_MIN_DAYS = max(int(os.environ.get('SEED_IDLE_MIN_DAYS', str(SEED_DAYS))), SEED_DAYS)
# Earner set (the owner, 11-21: keep the top earners seeding, yes). The labeled torrents
# with the most total_uploaded are never retired or unseeded as stalled. 0 = off.
SEED_KEEP_TOP_EARNERS = int(os.environ.get('SEED_KEEP_TOP_EARNERS', '30'))
# Active-seeding guard: remove_torrent() defers a torrent that uploaded within SEED_ACTIVE_DAYS (Deluge's
# time_since_upload), even past the SEED_DAYS floor; the same window is the `active` verdict of the seed-activity
# report (GET /seed-activity). 0 turns the guard and the verdict off. See seed_activity.py.
SEED_ACTIVE_DAYS = int(os.environ.get('SEED_ACTIVE_DAYS', '14'))
# The private tracker's hit-and-run minimum seeding time, in days (the tracker's rule, as the owner reports it).
# SEED_DAYS is the deliberate safety margin above it; a test pins SEED_DAYS >= TL_HNR_DAYS at the defaults.
TL_HNR_DAYS = int(os.environ.get('TL_HNR_DAYS', '14'))
SEED_ACTIVITY_INTERVAL = int(os.environ.get('SEED_ACTIVITY_INTERVAL', '21600'))
SEED_ACTIVITY_STATE = os.environ.get('SEED_ACTIVITY_STATE', '/data/seed_activity_state.json')
SEED_ACTIVITY_REPORT = os.environ.get('SEED_ACTIVITY_REPORT', '/data/seed_activity_report.json')
SEED_ACTIVITY_FIRST_DELAY = 600
UPGRADE_LANE_LABELS = (SONARR_UPG_LABEL, RADARR_UPG_LABEL, SONARR_UPG_PRIORITY_LABEL, RADARR_UPG_PRIORITY_LABEL)
SEED_RETIRE_LABELS = deluge_trim.parse_labels(
    os.environ.get('SEED_RETIRE_LABELS'),
    ('sonarr', 'radarr', 'lidarr', LIBRARY_SEED_LABEL) + UPGRADE_LANE_LABELS)
# Root of the movies library from the CONTAINER's perspective — used by
# /orphan-scan. Radarr may report paths from the host's perspective, so
# matching is done by filename basename rather than absolute path.
MOVIES_LIBRARY   = os.environ.get('MOVIES_LIBRARY', '/media/movies')
PLEX_URL         = os.environ.get('PLEX_URL', 'http://10.0.0.6:32400')
PLEX_TOKEN       = os.environ.get('PLEX_TOKEN', '')
# Translate Plex-container paths → arr-webhook-container paths for
# filesystem deletes. Comma-separated `plex_prefix:local_prefix` pairs.
# Default handles the standard split-mount setup: Plex sees /data/...,
# arr-webhook has /media/... mounts for the same shares.
PLEX_PATH_MAP = [
    tuple(pair.split(':', 1))
    for pair in os.environ.get(
        'PLEX_PATH_MAP',
        '/data/Movies:/media/movies,/data/TV Shows:/media/tv',
    ).split(',')
    if ':' in pair
]

def _map_prefix(p, pairs):
    """Rewrite path `p` using the first matching (from, to) prefix pair.
    Requires a directory boundary so a short prefix like `/data/M` doesn't
    accidentally match `/data/Movies` AND `/data/Music`."""
    if not p:
        return p
    for from_prefix, to_prefix in pairs:
        prefix = from_prefix.rstrip('/')
        if p == prefix or p.startswith(prefix + '/'):
            return to_prefix.rstrip('/') + p[len(prefix):]
    return p

def _translate_plex_path(p):
    return _map_prefix(p, PLEX_PATH_MAP)
# Comma-separated library titles to skip in plex-dupe-scan (case-insensitive).
PLEX_SKIP_LIBRARIES = {s.strip().lower() for s in os.environ.get('PLEX_SKIP_LIBRARIES', 'Adult,XXX,NSFW,Music,Music Videos').split(',') if s.strip()}
# Plex ratingKeys never touched by /plex-dupe-fix. Env var is the seed
# ("Melody keeps multiple Eras Tour versions"); runtime additions go
# into /data/plex_dupe_keep.json via the /plex-dupe-keep endpoint so
# updates don't require a rebuild.
PLEX_DUPE_KEEP = {s.strip() for s in os.environ.get('PLEX_DUPE_KEEP', '25705').split(',') if s.strip()}
PLEX_DUPE_KEEP_PATH = os.environ.get('PLEX_DUPE_KEEP_PATH', '/data/plex_dupe_keep.json')

def _load_plex_dupe_keep():
    """Merge the env-var seed with any runtime entries in the JSON file."""
    keys = set(PLEX_DUPE_KEEP)
    try:
        if os.path.exists(PLEX_DUPE_KEEP_PATH):
            with open(PLEX_DUPE_KEEP_PATH) as f:
                data = _json.load(f)
                for entry in data.get('entries', []):
                    if entry.get('plex_key'):
                        keys.add(str(entry['plex_key']))
    except Exception as e:
        log.warning(f'plex-dupe-keep load failed: {e}')
    return keys

def _save_plex_dupe_keep(entries):
    try:
        os.makedirs(os.path.dirname(PLEX_DUPE_KEEP_PATH), exist_ok=True)
        with open(PLEX_DUPE_KEEP_PATH, 'w') as f:
            _json.dump({'entries': entries}, f, indent=2)
    except Exception as e:
        log.error(f'plex-dupe-keep save failed: {e}')
        raise
PUSHOVER_TOKEN   = os.environ.get('PUSHOVER_TOKEN', '')
PUSHOVER_USER    = os.environ.get('PUSHOVER_USER', '')
IMPORTBLOCKED_INTERVAL = int(os.environ.get('IMPORTBLOCKED_INTERVAL', '900'))  # 15 min
# Bulk search pacing. One MoviesSearch over the whole library makes Radarr
# push every accepted release to Deluge back-to-back, so the client
# announces to the tracker for all of them at once. Private trackers
# rate-limit announces per-IP -- trip that and announces start timing out
# for *every* torrent, including the new release you wanted to be early on.
# Lower batch / higher delay is gentler on the tracker.
BULK_SEARCH_BATCH = int(os.environ.get('BULK_SEARCH_BATCH', '50'))
BULK_SEARCH_DELAY = int(os.environ.get('BULK_SEARCH_DELAY', '180'))  # secs between batches
# Yearly upgrade batched pass: how many movies/series per pass, and the
# minimum whole days between passes for a given service.
UPGRADE_BATCH_SIZE = int(os.environ.get('UPGRADE_BATCH_SIZE', '12'))
WEEKLY_UPGRADE_QUOTA = int(os.environ.get('WEEKLY_UPGRADE_QUOTA', '10'))


def advance_upgrade_cursor(cursor, total, size=None):
    """Advance the yearly-upgrade batch cursor by one pass.

    Returns (indices, next_cursor): up to `size` (default UPGRADE_BATCH_SIZE) consecutive
    indices starting at the clamped cursor, wrapping past the end back to 0,
    and where to resume on the next pass. A stale cursor from a larger catalog
    is clamped into range so it never indexes out of bounds; when total is
    zero there is nothing to search this pass.
    """
    if total <= 0:
        return [], 0
    clamped = max(0, min(cursor, total - 1))
    count = min(UPGRADE_BATCH_SIZE if size is None else max(1, size), total)
    indices = [(clamped + i) % total for i in range(count)]
    next_cursor = (clamped + count) % total
    return indices, next_cursor


def pick_upgrade_batch(ordered_ids, cursor, size, wanted, skip=()):
    """Walk ordered_ids from the clamped cursor (wrapping), keeping ids in `wanted` and not in `skip`, until
    `size` are kept or every id was looked at once. Returns (batch, next_cursor), next_cursor being the index
    after the last id looked at. Ids not in `wanted` (already at cutoff) are passed over, so a pass is spent
    only on items that can still upgrade."""
    total = len(ordered_ids)
    if total <= 0:
        return [], 0
    i = max(0, min(cursor, total - 1))
    want = max(1, size)
    batch, seen = [], 0
    while seen < total and len(batch) < want:
        item = ordered_ids[i]
        if item in wanted and item not in skip:
            batch.append(item)
        i = (i + 1) % total
        seen += 1
    return batch, i


# Before an upgrade search, refresh each item in the *arr (metadata plus a disk rescan) and wait for it, so the
# search and the grab gate compare against the file really on disk. A refresh that fails or outlasts this
# wait means nothing is searched that pass.
UPGRADE_REFRESH_WAIT_S = int(os.environ.get('UPGRADE_REFRESH_WAIT_S', '600'))
UPGRADE_REFRESH_POLL_S = 5
_ARR_COMMAND_DONE = {'completed', 'failed', 'aborted', 'cancelled', 'orphaned'}


def _arr_wait_command(url, key, cmd_id, wait_s=None):
    """Poll an *arr command until it ends. Returns its final status, or None if it is still running after
    wait_s (UPGRADE_REFRESH_WAIT_S) or cannot be read."""
    wait_s = UPGRADE_REFRESH_WAIT_S if wait_s is None else wait_s
    deadline = time.time() + wait_s
    while True:
        try:
            r = requests.get(f'{url}/api/v3/command/{cmd_id}', headers={'X-Api-Key': key}, timeout=15)
            r.raise_for_status()
            status = (r.json() or {}).get('status')
        except Exception as e:  # noqa: BLE001
            log.warning(f'command {cmd_id} status read failed: {type(e).__name__}')
            return None
        if status in _ARR_COMMAND_DONE:
            return status
        if time.time() >= deadline:
            return None
        time.sleep(UPGRADE_REFRESH_POLL_S)


def radarr_wants_search(movie):
    """A monitored movie worth an upgrade-pass search: its file is below the profile cutoff (quality or custom
    format score, as Radarr computes qualityCutoffNotMet), or it has no file yet and is available."""
    if not isinstance(movie, dict) or not movie.get('monitored'):
        return False
    mf = movie.get('movieFile') or {}
    if movie.get('hasFile') or mf:
        return bool(mf.get('qualityCutoffNotMet'))
    return bool(movie.get('isAvailable'))


def _radarr_has_file(movie):
    """The movie record has a file (so a search for it is an upgrade, not a missing-item search)."""
    return bool(isinstance(movie, dict) and (movie.get('hasFile') or movie.get('movieFile')))


def _sonarr_wanted_series_ids(kinds=('cutoff', 'missing')):
    """Series with at least one monitored episode below cutoff or missing, from Sonarr's wanted lists
    (kinds=('missing',): only series with a monitored missing episode)."""
    ids = set()
    hdr = {'X-Api-Key': SONARR_API_KEY}
    for kind in kinds:
        page = 1
        while True:
            r = requests.get(f'{SONARR_URL}/api/v3/wanted/{kind}', headers=hdr, timeout=60,
                             params={'page': page, 'pageSize': 1000, 'monitored': 'true'})
            r.raise_for_status()
            body = r.json() or {}
            recs = body.get('records') or []
            ids.update(e.get('seriesId') for e in recs if isinstance(e, dict) and e.get('seriesId'))
            if not recs or page * 1000 >= (body.get('totalRecords') or 0):
                break
            page += 1
    return ids


def _sonarr_series_wants_search(series_id, missing_only=False):
    """After a refresh: is this series still monitored with a file below cutoff or a missing episode?
    missing_only: only a missing episode counts."""
    hdr = {'X-Api-Key': SONARR_API_KEY}
    r = requests.get(f'{SONARR_URL}/api/v3/series/{series_id}', headers=hdr, timeout=15)
    r.raise_for_status()
    series = r.json() or {}
    if not series.get('monitored'):
        return False
    stats = series.get('statistics') or {}
    if (stats.get('episodeFileCount') or 0) < (stats.get('episodeCount') or 0):
        return True
    if missing_only:
        return False
    r = requests.get(f'{SONARR_URL}/api/v3/episodefile', headers=hdr, params={'seriesId': series_id},
                     timeout=30)
    r.raise_for_status()
    return any(isinstance(f, dict) and f.get('qualityCutoffNotMet') for f in (r.json() or []))


def refresh_and_confirm(service, ids, missing_only=False):
    """Refresh `ids` in Radarr/Sonarr (metadata plus disk rescan), wait for it, then re-check each one.
    Returns the ids that still want a search, or None when the refresh failed or ran past the wait (the
    caller then searches nothing). missing_only: only an item that is still missing is kept."""
    if not ids:
        return []
    if service == 'radarr':
        url, key, body = RADARR_URL, RADARR_API_KEY, {'name': 'RefreshMovie', 'movieIds': list(ids)}
    else:
        url, key, body = SONARR_URL, SONARR_API_KEY, {'name': 'RefreshSeries', 'seriesIds': list(ids)}
    try:
        r = requests.post(f'{url}/api/v3/command', headers={'X-Api-Key': key}, json=body, timeout=30)
        r.raise_for_status()
        cmd_id = (r.json() or {}).get('id')
    except Exception as e:  # noqa: BLE001
        log.warning(f'{service}: refresh before upgrade search failed to start: {type(e).__name__}')
        return None
    status = _arr_wait_command(url, key, cmd_id) if cmd_id else None
    if status != 'completed':
        log.warning(f'{service}: refresh before upgrade search ended {status or "unfinished"}; '
                    f'searching nothing this pass')
        return None
    keep = []
    for item in ids:
        try:
            if service == 'radarr':
                r = requests.get(f'{RADARR_URL}/api/v3/movie/{item}', headers={'X-Api-Key': key}, timeout=15)
                r.raise_for_status()
                movie = r.json()
                ok = radarr_wants_search(movie) and not (missing_only and _radarr_has_file(movie))
            elif missing_only:
                ok = _sonarr_series_wants_search(item, missing_only=True)
            else:
                ok = _sonarr_series_wants_search(item)
        except Exception as e:  # noqa: BLE001
            log.warning(f'{service}: re-check of {item} after refresh failed ({type(e).__name__}); not searching it')
            ok = False
        if ok:
            keep.append(item)
    dropped = len(ids) - len(keep)
    if dropped:
        log.info(f'{service}: {dropped} of {len(ids)} no longer need an upgrade after refresh; not searching them')
    return keep

UPGRADE_BATCH_INTERVAL_DAYS = int(os.environ.get('UPGRADE_BATCH_INTERVAL_DAYS', '3'))
# Sonarr batches are much smaller: one SeriesSearch fans out to every
# monitored episode in that series, so 50 series is an order of magnitude
# more announces than 50 movies. Tune down further if the tracker complains.
SONARR_BULK_SEARCH_BATCH = int(os.environ.get('SONARR_BULK_SEARCH_BATCH', '10'))

PROPER_REPACK_RE = re.compile(r'\b(PROPER|REPACK|RERIP)\b', re.IGNORECASE)
EPISODE_RE       = re.compile(r'S\d{2}E\d{2}', re.IGNORECASE)
# Season token (S01, S01E02, ...). Group 1 is the season number. Defined here
# (alongside EPISODE_RE) so the season-pack helpers can use it; re-used by the
# /fix-stuck-upgrade-tags route far below.
SEASON_RE = re.compile(r'[Ss](\d{1,2})(?:[Ee]\d{1,3})?')

def _is_hevc(codec):
    """Plex/*arr videoCodec value is HEVC (hevc, h265, x265)."""
    return isinstance(codec, str) and re.sub(r'[^a-z0-9]', '', codec.lower()) in ('hevc', 'h265', 'x265')


def codec_rank(name):
    n = (name or '').lower()
    if re.search(r'hevc|x265|h\.?265', n):
        return 2
    if re.search(r'avc|x264|h\.?264', n):
        return 1
    return 0

session = requests.Session()
_recent_upgrade_download_ids = set()
_upgrade_dedupe_lock = threading.Lock()

# ── Arr API helpers ──────────────────────────────────────────────────────────

def add_year_stripped_variants(variants):
    """Additively extend a set of lowercased title variants with year-stripped
    forms, so a series stored as 'Very Important People (2023)' also matches
    releases named without the disambiguation year. Originals are always kept;
    only trailing 4-digit years are stripped — never when the year IS the whole
    title ('1923'), and never non-year parentheticals ('the office (us)')."""
    out = set()
    for v in variants:
        if not isinstance(v, str) or not v:
            continue
        out.add(v)
        stripped = re.sub(r'\s*\(\d{4}\)\s*$', '', v)
        if stripped == v:
            # Bare trailing year, but only when preceded by other words.
            stripped = re.sub(r'\s+\d{4}$', '', v)
        stripped = stripped.strip()
        if (stripped and stripped != v
                and max((len(w) for w in stripped.split()), default=0) >= 3):
            out.add(stripped)
    return out

def get_sonarr_series_titles(series_id):
    """Return a set of title variants for a Sonarr series. Alt titles
    ignored — same reason as Radarr: TMDB alt titles have caused
    catastrophic over-matching in dedup."""
    try:
        r = requests.get(
            f'{SONARR_URL}/api/v3/series/{series_id}',
            headers={'X-Api-Key': SONARR_API_KEY},
            timeout=10
        )
        r.raise_for_status()
        data = r.json()
        titles = {data.get('title', ''), data.get('originalTitle', '')}
        normalized = {t.lower() for t in titles if t}
        normalized = add_year_stripped_variants(normalized)
        log.info(f'Sonarr series {series_id} title variants: {normalized}')
        return normalized
    except Exception as e:
        log.error(f'Failed to fetch Sonarr series {series_id}: {e}')
        return set()

def get_radarr_movie_titles(movie_id):
    """Return a set of title variants for a Radarr movie. We deliberately
    IGNORE alternateTitles — Radarr's TMDB-sourced alt-title list has
    included single digits, common English words, and other tokens that
    matched millions of unrelated torrents. Primary title and originalTitle
    are enough for dedup identification; we already require the release
    year to match separately, which catches remakes."""
    try:
        r = requests.get(
            f'{RADARR_URL}/api/v3/movie/{movie_id}',
            headers={'X-Api-Key': RADARR_API_KEY},
            timeout=10
        )
        r.raise_for_status()
        data = r.json()
        titles = {data.get('title', ''), data.get('originalTitle', '')}
        normalized = {t.lower() for t in titles if t}
        log.info(f'Radarr movie {movie_id} title variants: {normalized}')
        return normalized
    except Exception as e:
        log.error(f'Failed to fetch Radarr movie {movie_id}: {e}')
        return set()

# ── Deluge helpers ───────────────────────────────────────────────────────────

def deluge_login():
    resp = session.post(
        f'{DELUGE_URL}/json',
        json={'method': 'auth.login', 'params': [DELUGE_PASSWORD], 'id': 1},
        timeout=10
    )
    resp.raise_for_status()
    if not resp.json().get('result'):
        raise Exception('Deluge login failed')
    log.info('Logged in to Deluge')

def ensure_label_exists():
    resp = session.post(
        f'{DELUGE_URL}/json',
        json={'method': 'label.get_labels', 'params': [], 'id': 2},
        timeout=10
    )
    resp.raise_for_status()
    labels = resp.json().get('result', [])
    if SUPERSEDED_LABEL not in labels:
        session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'label.add', 'params': [SUPERSEDED_LABEL], 'id': 3},
            timeout=10
        )
        log.info(f'Created label: {SUPERSEDED_LABEL}')

_created_labels_cache = set()
_created_labels_lock = threading.Lock()

def _ensure_deluge_label(label):
    """Deluge silently rejects set-label calls for labels that don't
    exist yet. Auto-create on first use. Serialized with a lock so
    concurrent grab webhooks don't race on the cache check."""
    if not label:
        return
    with _created_labels_lock:
        if label in _created_labels_cache:
            return
        try:
            resp = session.post(
                f'{DELUGE_URL}/json',
                json={'method': 'label.get_labels', 'params': [], 'id': 40},
                timeout=10,
            )
            resp.raise_for_status()
            existing = set(resp.json().get('result') or [])
            _created_labels_cache.update(existing)
            if label not in existing:
                session.post(
                    f'{DELUGE_URL}/json',
                    json={'method': 'label.add', 'params': [label], 'id': 41},
                    timeout=10,
                ).raise_for_status()
                _created_labels_cache.add(label)
                log.info(f'Auto-created Deluge label: {label}')
        except Exception as e:
            log.warning(f'ensure_label({label}) failed: {e}')

def set_torrent_label(torrent_hash, label):
    if _glacier_label_guard(torrent_hash, label) or _watch_label_guard(torrent_hash, label):
        return
    _ensure_deluge_label(label)
    resp = session.post(
        f'{DELUGE_URL}/json',
        json={'method': 'label.set_torrent', 'params': [torrent_hash, label], 'id': 4},
        timeout=10
    )
    resp.raise_for_status()
    log.info(f'Set label "{label}" on {torrent_hash}')

def move_torrent_storage(torrent_hash, dest):
    if is_library_path(dest):
        log.warning(f'library-move-refused: {torrent_hash} -> {dest} is inside the Plex library; not moving')
        return False
    resp = session.post(
        f'{DELUGE_URL}/json',
        json={'method': 'core.move_storage', 'params': [[torrent_hash], dest], 'id': 5},
        timeout=30
    )
    resp.raise_for_status()
    log.info(f'Moved {torrent_hash} to {dest}')
    _invalidate_snapshot()

    # Deluge moves the files in the background and only updates save_path when they are done, so a read right
    # after move_storage usually still shows the old path. Check once now; if it hasn't landed, keep checking in
    # a thread and record a failure only if it never does.
    if _move_landed(torrent_hash, dest) is False:
        threading.Thread(target=_verify_move, args=(torrent_hash, dest), daemon=True, name='move-verify').start()
    return True


MOVE_VERIFY_POLL_S = 10.0
MOVE_VERIFY_TRIES = 180  # 30 min: a large file moving between disks takes minutes


def _move_landed(torrent_hash, dest):
    """True/False from a fresh single-torrent save_path read (never the cached snapshot); None when Deluge can't
    say (torrent gone, bad reply)."""
    try:
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.get_torrents_status', 'params': [{'id': [torrent_hash]}, ['save_path']], 'id': 6},
            timeout=10,
        )
        st = (resp.json().get('result') or {}).get(torrent_hash)
    except Exception as e:  # noqa: BLE001
        log.warning(f'Failed to verify move for {torrent_hash}: {e}')
        return None
    if not isinstance(st, dict):
        return None
    return (st.get('save_path') or '').startswith(dest)


def _verify_move(torrent_hash, dest, tries=None, poll_s=None):
    tries = max(int(MOVE_VERIFY_TRIES if tries is None else tries), 1)
    poll = MOVE_VERIFY_POLL_S if poll_s is None else poll_s
    for i in range(tries):
        time.sleep(poll)
        landed = _move_landed(torrent_hash, dest)
        if landed is None or landed:
            return landed
    log.error(f'Move verification failed: {torrent_hash} did not land at expected destination {dest}')
    record_activity('supersede-move-failed', f'torrent {torrent_hash} move to {dest} failed')
    return False

def _torrent_has_local_data(torrent_hash):
    """True if Deluge reports data on disk for this torrent (total_done > 0).

    FAIL-SAFE toward 'has data': on any lookup error, missing torrent, or
    ambiguous result this returns True, so we never withhold the normal
    supersede move (or trigger the orphan reaper) on a transient glitch. A
    mount race makes a *complete* torrent momentarily read total_done=0 —
    treating 'unknown' as 'has data' is what keeps us from acting on that."""
    try:
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.get_torrents_status',
                  'params': [{'id': [torrent_hash]}, ['total_done']], 'id': 8},
            timeout=10,
        )
        resp.raise_for_status()
        st = (resp.json().get('result') or {}).get(torrent_hash)
        if not st:
            return True  # unknown torrent -> don't withhold the move
        return (st.get('total_done') or 0) > 0
    except Exception as e:
        log.warning(f'{torrent_hash}: data-size probe failed ({e}); assuming data present')
        return True


def _torrent_save_path(torrent_hash):
    """Return the torrent's save_path string, or None on any failure."""
    try:
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.get_torrents_status',
                  'params': [{'id': [torrent_hash]}, ['save_path']], 'id': 8},
            timeout=10,
        )
        resp.raise_for_status()
        st = (resp.json().get('result') or {}).get(torrent_hash)
        if not st or not isinstance(st, dict):
            return None
        sp = st.get('save_path')
        if isinstance(sp, str):
            return sp
        return None
    except Exception as e:
        log.warning(f'{torrent_hash}: save_path probe failed ({e})')
        return None


def _torrent_inflight_state(torrent_hash):
    """(state, progress) when Deluge reports this torrent as NOT fully
    downloaded, else None. FAIL-SAFE toward None ("complete / unknown"):
    any lookup error, missing torrent or missing field returns None so the
    caller falls back to the plain relabel+move path on a glitch."""
    try:
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.get_torrents_status',
                  'params': [{'id': [torrent_hash]}, ['state', 'progress']], 'id': 8},
            timeout=10,
        )
        resp.raise_for_status()
        st = (resp.json().get('result') or {}).get(torrent_hash)
        if not st or st.get('state') is None or st.get('progress') is None:
            return None
        progress = float(st['progress'])
        if progress >= 100.0:
            return None
        return st['state'], progress
    except Exception as e:
        log.warning(f'{torrent_hash}: in-flight probe failed ({e}); treating as complete')
        return None


def release_inflight_superseded(torrent_hash, state, progress, resume=True):
    """A superseded torrent that has NOT finished must be allowed to finish,
    never removed (the owner's policy: the label is `superseded`, lift the speed
    limit, let it download to 100% and seed; cleanup_superseded reaps it after
    SEED_DAYS). The radarr-upgrade/sonarr-upgrade lanes carry a per-torrent
    max_download_speed that PERSISTS after relabel (the `superseded` label has
    apply_max False), so a 30 KB/s cap would otherwise crawl forever. Clear the
    cap (and the per-torrent connection cap stuck_plan puts on the upgrade lane)
    and resume a paused torrent (unless resume=False: an import from the
    seedbox while nothing may download at home). Best-effort: never raises."""
    try:
        session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.set_torrent_options',
                  'params': [[torrent_hash], {'max_download_speed': -1, 'max_connections': -1}], 'id': 13},
            timeout=10,
        ).raise_for_status()
        resumed = resume and state == 'Paused'
        if resumed:
            session.post(
                f'{DELUGE_URL}/json',
                json={'method': 'core.resume_torrent', 'params': [[torrent_hash]], 'id': 14},
                timeout=10,
            ).raise_for_status()
        log.info(f'{torrent_hash}: superseded while incomplete ({state}, {progress:.2f}%) -- '
                 f'download cap cleared{", resumed" if resumed else ""}'
                 f'{"; will finish and seed" if resume or state != "Paused" else "; left paused (remote import)"}')
        record_activity('supersede-inflight-released',
                        f'torrent {torrent_hash} superseded at {progress:.2f}% ({state}): cap cleared, left to finish')
    except Exception as e:
        log.warning(f'{torrent_hash}: could not release in-flight superseded torrent: {e}')


# Deluge-side library roots. A torrent whose save_path is under one of these
# seeds straight out of the Plex library ("library-seed"): moving its storage
# or deleting its data destroys library files.
LIBRARY_ROOTS = ('/data/Media/Movies', '/data/Media/TV Shows', '/data/Media/TV Shows - Asian')


def is_library_path(deluge_path):
    if not isinstance(deluge_path, str) or not deluge_path:
        return False
    try:
        p = posixpath.normpath(deluge_path)
    except Exception:
        return False
    if not p.startswith('/'):
        return False
    lp = p.lower()
    for root in LIBRARY_ROOTS:
        rp = root.lower()
        if p == root or p.startswith(root + '/') or lp == rp or lp.startswith(rp + '/'):
            return True
    return False


def supersede_torrent(torrent_hash, resume=True):
    # Never removes anything. An incomplete torrent keeps the `superseded`
    # label but has its download cap lifted (and is resumed if paused) so it
    # finishes, seeds, and is reaped by cleanup_superseded after SEED_DAYS.
    # Its partial data is NOT moved mid-download. A Queued torrent at exactly
    # 0% also stays on the existing queued_superseded_targets reaper path.
    inflight = _torrent_inflight_state(torrent_hash)
    set_torrent_label(torrent_hash, SUPERSEDED_LABEL)
    # Library-seed guard: skip both release_inflight and move for library paths.
    save_path = _torrent_save_path(torrent_hash)
    if is_library_path(save_path):
        log.warning(f'{torrent_hash}: library-seed {save_path} — skipping release and move')
        record_activity('supersede-library-seed',
                        f'torrent {torrent_hash} superseded but seeds from the library ({save_path}) -- relabeled only, not moved')
        return
    if inflight is not None:
        release_inflight_superseded(torrent_hash, *inflight, resume=resume)
        return
    # Guard the move: core.move_storage on a torrent whose files are already
    # gone does NOT fail — it relocates the now-fileless torrent to SEEDING_DIR,
    # where it sits at 0% forever, never accrues seeding_time, and so
    # cleanup_superseded (which gates on the seed window) can never reap it.
    # That is exactly the pile of 0%/paused "superseded" orphans. Only move
    # when the data is actually present. Hardlinked imports (the intended *arr
    # config) keep the download inode, so this guard is a no-op in the normal
    # case; it only bites when a non-hardlinked import already destroyed the
    # old copy before the supersede ran.
    if _torrent_has_local_data(torrent_hash):
        move_torrent_storage(torrent_hash, SEEDING_DIR)
    else:
        log.warning(f'{torrent_hash}: no local data at supersede time — labeled '
                    f'superseded but NOT moved (a move would create a 0% orphan '
                    f'at {SEEDING_DIR})')
        record_activity('supersede-no-data',
                        f'torrent {torrent_hash} superseded with no local data — '
                        f'not moved (orphan avoided; reaped by cleanup)')

# Samples and release clutter (.nfo, .txt, .sfv, proof pictures:
# episode_retention.is_junk) only matter while a torrent seeds. When a removal
# keeps the files, they are deleted right after the entry is gone, leaving the
# videos and subtitles; RAR sets in the library are queued for unpacking
# (Plex can't play .rar).
SAMPLE_MAX_BYTES = 2 * 1024 ** 3  # a "sample" bigger than this is not deleted
JUNK_MAX_BYTES = 50 * 1024 ** 2   # nor a "junk" file bigger than this


def _keep_data_cleanup_plan(torrent_hash):
    """Read BEFORE a keep-data removal: (sample and junk paths to delete,
    library RAR sets to unpack), as local paths. ([], []) on any doubt: lookup
    failure, or another torrent with the same name and save_path (a cross-seed
    still using the files). Samples and junk also need a real main video in the
    torrent (the "sample" might be the release, and a RAR-only release keeps
    its files until unpacked); RAR sets only count under the library, where
    nothing else would ever unpack them. Only files the torrent lists are
    touched, never anything an *arr or Plex wrote next to them."""
    try:
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.get_torrent_status',
                  'params': [torrent_hash, ['name', 'save_path', 'files']], 'id': 10},
            timeout=10,
        )
        resp.raise_for_status()
        st = resp.json().get('result') or {}
    except Exception as e:
        log.warning(f'{torrent_hash}: cleanup lookup failed ({e}); samples/rars left alone')
        return [], []
    save_path, files = st.get('save_path'), st.get('files')
    if not isinstance(save_path, str) or not save_path or not isinstance(files, list):
        return [], []
    rels = [f.get('path') or '' for f in files if isinstance(f, dict)]
    samples = [r for r in rels if episode_retention.is_sample(r)]
    junk = [r for r in rels if episode_retention.is_junk(r) and r not in samples]
    if not any(episode_retention.is_main_video(r) for r in rels):
        samples, junk = [], []
    deluge_paths = [posixpath.normpath(posixpath.join(save_path, r)) for r in rels]
    rsets = rar_extract.rar_sets(deluge_paths) if is_library_path(save_path) else []
    if rsets:  # the RAR queue owns its .sfv files
        owned = {v for rs in rsets for v in rs['extras']}
        junk = [r for r in junk if posixpath.normpath(posixpath.join(save_path, r)) not in owned]
    samples = [(r, SAMPLE_MAX_BYTES) for r in samples] + [(r, JUNK_MAX_BYTES) for r in junk]
    if not samples and not rsets:
        return [], []
    try:
        others = get_all_torrents(['name', 'save_path'])
    except Exception as e:
        log.warning(f'{torrent_hash}: cross-seed check failed ({e}); samples/rars left alone')
        return [], []
    sp = posixpath.normpath(save_path)
    if any(h != torrent_hash and t.get('name') == st.get('name')
           and posixpath.normpath(t.get('save_path') or '/') == sp for h, t in (others or {}).items()):
        return [], []
    out = []
    for r, cap in samples:
        local = _deluge_to_local(posixpath.normpath(posixpath.join(save_path, r)))
        try:
            if local and os.path.isfile(local) and os.path.getsize(local) <= cap:
                out.append(local)
        except OSError:
            continue
    local_sets = [{'first': _deluge_to_local(rs['first']),
                   'volumes': [_deluge_to_local(v) for v in rs['volumes']],
                   'extras': [_deluge_to_local(v) for v in rs['extras']]} for rs in rsets]
    return out, local_sets


def _delete_samples(paths, torrent_hash):
    for p in paths:
        try:
            os.remove(p)
            log.info(f'{torrent_hash}: deleted leftover {p}')
        except OSError as e:
            log.warning(f'{torrent_hash}: could not delete leftover {p} ({e})')
    for d in sorted({os.path.dirname(p) for p in paths}, reverse=True):
        if os.path.basename(d).lower() in {'sample', 'samples'} | episode_retention.JUNK_IMG_DIRS:
            try:
                os.rmdir(d)
            except OSError:
                pass


# ── Library RAR sets: unpack once nothing seeds them ────────────────────────
RAR_QUEUE_PATH = os.environ.get('RAR_QUEUE_PATH', '/data/rar_extract_queue.json')
RAR_EXTRACT_INTERVAL = int(os.environ.get('RAR_EXTRACT_INTERVAL', '900'))
RAR_EXTRACT_ENABLED = os.environ.get('RAR_EXTRACT_ENABLED', '1').lower() not in ('0', 'false', 'no', 'off')
RAR_MIN_TORRENTS = int(os.environ.get('RAR_MIN_TORRENTS', '50'))  # fewer from Deluge = glitch, do nothing
_rar_queue_lock = threading.Lock()  # short: load/modify/save of the queue file
_rar_run_lock = threading.Lock()    # long: one extraction pass at a time


def _queue_rar_sets(rsets, source):
    try:
        with _rar_queue_lock:
            q = rar_extract.load_queue(RAR_QUEUE_PATH)
            added = sum(1 for rs in rsets if rar_extract.enqueue(q, rs, source, time.time()))
            if added:
                rar_extract.save_queue(RAR_QUEUE_PATH, q)
        if added:
            log.info(f'[rar] queued {added} library RAR set(s) from {source} for unpacking')
        return added
    except Exception as e:
        log.warning(f'[rar] could not queue RAR sets from {source}: {e}')
        return 0


def _library_local_roots():
    return [local for deluge, local in DELUGE_PATH_MAP
            if episode_retention.under_media(deluge) and os.path.isdir(local) and os.access(local, os.W_OK)]


def _owned_local_paths():
    """Every file a live torrent owns, as local paths. Raises on any doubt so
    callers do nothing rather than unpack (and delete) a seeding set."""
    ts = _deluge_rpc('core.get_torrents_status', [{}, ['save_path', 'files']]) or {}
    if len(ts) < RAR_MIN_TORRENTS or any(not isinstance(t.get('files'), list) for t in ts.values()):
        raise RuntimeError(f'Deluge returned {len(ts)} torrents or incomplete file lists')
    return {posixpath.normpath(_deluge_to_local(posixpath.join(t.get('save_path') or '', f.get('path') or '')))
            for t in ts.values() for f in t['files']}


def scan_library_rar_sets():
    """Library RAR sets that no live torrent owns."""
    deluge_login()
    owned = _owned_local_paths()
    out = []
    for root in _library_local_roots():
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if not x.startswith('.')]
            for rs in rar_extract.rar_sets([os.path.join(d, n) for n in files]):
                if not any(posixpath.normpath(v) in owned for v in rs['volumes']):
                    out.append(rs)
    return out


def _rescan_arr_for(local_path):
    """Ask the owning *arr to rescan the series/movie folder holding local_path."""
    deluge_path = _local_to_deluge(local_path)
    for who, url, key, ep, cmd, idk in (('Sonarr', SONARR_URL, SONARR_API_KEY, 'series', 'RescanSeries', 'seriesId'),
                                        ('Radarr', RADARR_URL, RADARR_API_KEY, 'movie', 'RescanMovie', 'movieId')):
        if not key:
            continue
        try:
            r = requests.get(f'{url}/api/v3/{ep}', headers={'X-Api-Key': key}, timeout=60)
            r.raise_for_status()
            for item in r.json() or []:
                root = (item.get('path') or '').rstrip('/')
                if root and (deluge_path == root or deluge_path.startswith(root + '/')):
                    requests.post(f'{url}/api/v3/command', headers={'X-Api-Key': key},
                                  json={'name': cmd, idk: item['id']}, timeout=30).raise_for_status()
                    return f'{who} {cmd} {item.get("title")}'
        except Exception as e:
            log.warning(f'[rar] {who} rescan lookup for {local_path} failed: {e}')
    return None


_EP_RE = re.compile(r'(?i)(?:^|[^a-z0-9])S(\d{1,2})((?:[ ._-]?E\d{1,3})+)(?![0-9])')


_EP_RANGE_RE = re.compile(r'-(\d{2,3})(?![0-9])(?!p)', re.I)


_NX_RE = re.compile(r'(?i)(?:^|[^a-z0-9])(\d{1,2})x(\d{2,3})(?![0-9])')


_NX_MORE_RE = re.compile(r'(?i)(?:x(\d{2,3})|-(?:\d{1,2}x)?(\d{2,3}))(?![0-9])(?!p)')


def _nx_episodes(base):
    """[(season, episode), ...] from an NxNN name (scene DVD rips: show.3x01.title.avi)."""
    m = _NX_RE.search(base)
    if not m:
        return []
    season, eps, pos = int(m.group(1)), [int(m.group(2))], m.end()
    while True:
        n = _NX_MORE_RE.match(base, pos)
        if not n:
            break
        if n.group(1):
            eps.append(int(n.group(1)))
        elif int(n.group(2)) > eps[-1]:
            eps += list(range(eps[-1] + 1, int(n.group(2)) + 1))
        pos = n.end()
    return [(season, e) for e in eps]

def _episodes_in_name(name):
    """[(season, episode), ...] from an SxxEyy file name: SxxEyyEzz, SxxEyy-Ezz
    and SxxEyy-zz (a range) included. Falls back to NxNN names (3x01, 3x01x02,
    3x01-02, 3x01-3x02). [] if none."""
    base = os.path.basename(name or '')
    m = _EP_RE.search(base)
    if not m:
        return _nx_episodes(base)
    season = int(m.group(1))
    eps = [int(e) for e in re.findall(r'(?i)E(\d{1,3})', m.group(2))]
    rng = _EP_RANGE_RE.match(base, m.end())
    if rng and int(rng.group(1)) > eps[-1]:
        eps += list(range(eps[-1] + 1, int(rng.group(1)) + 1))
    elif len(eps) == 2 and eps[1] > eps[0] + 1 and re.search(r'(?i)-E\d', m.group(2)):
        eps = list(range(eps[0], eps[1] + 1))
    return [(season, e) for e in eps]


def _arr_items(kind, cache):
    """Sonarr series ('series') or Radarr movies ('movie'), fetched once per pass. Raises on API errors."""
    if kind not in cache:
        url, key = (SONARR_URL, SONARR_API_KEY) if kind == 'series' else (RADARR_URL, RADARR_API_KEY)
        if not key:
            cache[kind] = []
        else:
            r = requests.get(f'{url}/api/v3/{kind}', headers={'X-Api-Key': key}, timeout=60)
            r.raise_for_status()
            cache[kind] = r.json() or []
    return cache[kind]


def _owning_item(items, deluge_path):
    """The *arr item whose folder holds deluge_path (deepest match), or None."""
    best, best_len = None, -1
    for item in items or []:
        root = (item.get('path') or '').rstrip('/')
        if root and (deluge_path == root or deluge_path.startswith(root + '/')) and len(root) > best_len:
            best, best_len = item, len(root)
    return best


def _arr_episode_files(series_id, cache):
    """Sonarr's episode files for one series, fetched once per pass. Raises on API errors."""
    key = ('episodefile', series_id)
    if key not in cache:
        r = requests.get(f'{SONARR_URL}/api/v3/episodefile', headers={'X-Api-Key': SONARR_API_KEY},
                         params={'seriesId': series_id}, timeout=30)
        r.raise_for_status()
        cache[key] = r.json() or []
    return cache[key]


def _arr_file_paths(item, files):
    root = (item.get('path') or '').rstrip('/')
    out = set()
    for f in files:
        if f.get('path'):
            out.add(f['path'])
        if root and f.get('relativePath'):
            out.add(f'{root}/{f["relativePath"]}')
    return out


def _arr_tracker_of(local_path, cache):
    """'Radarr' or 'Sonarr' when that *arr holds local_path as its movie or episode file, else None.
    Raises on an API error, so a caller that cannot tell keeps the file."""
    p = _local_to_deluge(local_path)
    movie = _owning_item(_arr_items('movie', cache), p)
    if movie and p in _arr_file_paths(movie, [movie.get('movieFile') or {}]):
        return 'Radarr'
    series = _owning_item(_arr_items('series', cache), p)
    if series and series.get('id') is not None and p in _arr_file_paths(series, _arr_episode_files(series['id'], cache)):
        return 'Sonarr'
    return None


def rar_set_action(rset, cache=None, contents=None):
    """Unpack or delete one library RAR set (the owner, 2026-11-07).
    -> {'action': 'unpack'|'delete'|'skip'|'error', 'reason': str, 'arr': title}
    delete: the owning Sonarr series has a file for every episode in the set,
            or the owning Radarr movie has a file.
    unpack: the set holds a video the *arr has no file for.
    skip:   a firm no (volumes missing from the set, no video inside, no SxxEyy/NxNN in a name, an episode Sonarr
            doesn't list, no owning *arr item). Parked for a human; nothing touched.
    error:  lsar or an *arr API failed; retried like a failed unpack."""
    cache = {} if cache is None else cache
    gone = rar_extract.missing_volumes(rset)
    if gone:
        return {'action': 'skip', 'reason': f'incomplete set: {len(gone)} volume(s) missing (first {gone[0]})'}
    lst = (contents or rar_extract.list_contents)(rset['first'])
    if not lst.get('ok'):
        return {'action': 'error', 'reason': lst.get('error') or 'lsar failed'}
    videos = [f for f in lst.get('files') or [] if episode_retention.is_main_video(f)]
    if not videos:
        return {'action': 'skip', 'reason': 'no video inside'}
    dp = _local_to_deluge(rset['first'])
    try:
        series = _owning_item(_arr_items('series', cache), dp)
        movie = None if series else _owning_item(_arr_items('movie', cache), dp)
    except Exception as e:
        return {'action': 'error', 'reason': f'*arr lookup failed: {str(e)[:200]}'}
    if series:
        title = series.get('title')
        want = set()
        for v in videos:
            eps = _episodes_in_name(v)
            if not eps:
                return {'action': 'skip', 'reason': f'no SxxEyy/NxNN in {os.path.basename(v)}', 'arr': title}
            want.update(eps)
        try:
            r = requests.get(f'{SONARR_URL}/api/v3/episode', params={'seriesId': series['id']},
                             headers={'X-Api-Key': SONARR_API_KEY}, timeout=60)
            r.raise_for_status()
            have = {(e.get('seasonNumber'), e.get('episodeNumber')): bool(e.get('hasFile')) for e in r.json() or []}
        except Exception as e:
            return {'action': 'error', 'reason': f'Sonarr episode lookup failed: {str(e)[:200]}', 'arr': title}
        unknown = sorted(want - set(have))
        if unknown:
            s0, e0 = unknown[0]
            return {'action': 'skip', 'arr': title,
                    'reason': f'{len(unknown)} episode(s) not in Sonarr (first S{s0:02d}E{e0:02d})'}
        missing = [k for k in want if not have[k]]
        if missing:
            return {'action': 'unpack', 'arr': title,
                    'reason': f'Sonarr is missing {len(missing)} of {len(want)} episode(s)'}
        return {'action': 'delete', 'arr': title, 'reason': f'Sonarr has all {len(want)} episode(s)'}
    if movie:
        if movie.get('hasFile'):
            return {'action': 'delete', 'arr': movie.get('title'), 'reason': 'Radarr has the movie'}
        return {'action': 'unpack', 'arr': movie.get('title'), 'reason': 'Radarr has no file'}
    return {'action': 'skip', 'reason': 'no Sonarr/Radarr item owns this folder'}


# ── Season-pack RAR torrents seeding from the library: extract + evict ─────
RAR_PACK_SETTLE_POLLS = int(os.environ.get('RAR_PACK_SETTLE_POLLS', '60'))


def _same_filesystem(path_a, path_b, stat=os.stat):
    """True when both local paths exist on one filesystem (same st_dev), so a
    move_storage between them is a rename, never a copy of ~100 GB."""
    try:
        return stat(path_a).st_dev == stat(path_b).st_dev
    except (OSError, ValueError):
        return False


def _torrent_pack_info(torrent_hash):
    """name/label/save_path/files for one torrent, or None."""
    try:
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.get_torrent_status',
                  'params': [torrent_hash, ['name', 'label', 'save_path', 'files']], 'id': 11},
            timeout=15,
        )
        resp.raise_for_status()
        st = resp.json().get('result') or {}
        return st if isinstance(st, dict) and st.get('save_path') else None
    except Exception as e:
        log.warning(f'{torrent_hash}: rar-pack lookup failed ({e})')
        return None


def plan_rar_pack(torrent_hash, info, cache=None, contents=None, stat=os.stat):
    """Plan the eviction of one library torrent. Pure reads (lsar, *arr GETs, stat).
    -> {'hash', 'name', 'action': 'evict'|'refuse', 'reason', 'same_filesystem',
        'episodes': n, 'extract': [{'set': rset, 'files': [inner names], 'episodes': [(s, e)]}]}
    Refuses unless the save_path is in the library, the file list holds RAR
    volumes, the sets hold more than one distinct episode, the owning Sonarr
    series lists every episode, and nothing needed is ambiguous."""
    cache = {} if cache is None else cache
    save_path = info.get('save_path') or ''
    out = {'hash': torrent_hash, 'name': info.get('name'), 'action': 'refuse', 'reason': '',
           'same_filesystem': None, 'episodes': 0, 'extract': []}
    if not is_library_path(save_path):
        out['reason'] = 'save_path is not in the Plex library'
        return out
    rels = [f.get('path') or '' for f in info.get('files') or [] if isinstance(f, dict)]
    if not rar_extract.has_rar_volumes(rels):
        out['reason'] = 'no RAR volumes in the torrent'
        return out
    if (info.get('label') or '') == SUPERSEDED_LABEL:
        out['reason'] = 'already labeled superseded'
        return out
    rsets = rar_extract.rar_sets([posixpath.normpath(posixpath.join(save_path, r)) for r in rels])
    if not rsets:
        out['reason'] = 'RAR volumes form no complete set'
        return out
    local_sets = [{'first': _deluge_to_local(rs['first']),
                   'volumes': [_deluge_to_local(v) for v in rs['volumes']],
                   'extras': [_deluge_to_local(v) for v in rs['extras']]} for rs in rsets]
    if not all(rs['first'] and all(rs['volumes']) for rs in local_sets):
        out['reason'] = 'a RAR path has no local mount'
        return out
    seeding_local = _deluge_to_local(SEEDING_DIR)
    out['same_filesystem'] = bool(seeding_local) and _same_filesystem(
        os.path.dirname(local_sets[0]['first']), seeding_local, stat)
    try:
        series = _owning_item(_arr_items('series', cache), posixpath.normpath(save_path))
    except Exception as e:
        out['reason'] = f'*arr lookup failed: {str(e)[:200]}'
        return out
    if not series:
        out['reason'] = 'no Sonarr series owns this folder'
        return out
    try:
        r = requests.get(f'{SONARR_URL}/api/v3/episode', params={'seriesId': series['id']},
                         headers={'X-Api-Key': SONARR_API_KEY}, timeout=60)
        r.raise_for_status()
        have = {(e.get('seasonNumber'), e.get('episodeNumber')): bool(e.get('hasFile')) for e in r.json() or []}
    except Exception as e:
        out['reason'] = f'Sonarr episode lookup failed: {str(e)[:200]}'
        return out
    all_eps = set()
    for rs in local_sets:
        lst = (contents or rar_extract.list_contents)(rs['first'])
        if not lst.get('ok'):
            out['reason'] = lst.get('error') or 'lsar failed'
            return out
        names = []
        for v in (f for f in lst.get('files') or [] if episode_retention.is_main_video(f)):
            eps = _episodes_in_name(v)
            if not eps:
                out['reason'] = f'no SxxEyy/NxNN in {os.path.basename(v)}'
                return out
            all_eps.update(eps)
            unknown = [k for k in eps if k not in have]
            if unknown:
                out['reason'] = f'episode S{unknown[0][0]:02d}E{unknown[0][1]:02d} not in Sonarr'
                return out
            if not all(have[k] for k in eps):
                names.append((v, eps))
        if names:
            out['extract'].append({'set': rs, 'files': [n for n, _ in names],
                                   'episodes': sorted({k for _, eps in names for k in eps})})
    out['episodes'] = len(all_eps)
    if len(all_eps) < 2:
        out['reason'] = 'not a season pack (fewer than two episodes inside)'
        return out
    out['action'] = 'evict'
    n = sum(len(x['files']) for x in out['extract'])
    out['reason'] = (f'extract {n} missing file(s) then evict to {SEEDING_DIR}' if n
                     else f'Sonarr has every episode; evict to {SEEDING_DIR}')
    return out


def _wait_rar_pack_settled(torrent_hash, sleep=time.sleep, poll_seconds=10):
    """After move + recheck: True once the torrent is out of Checking/Moving
    with no Error and 100% progress. Same polling idea as season_migration."""
    for _ in range(RAR_PACK_SETTLE_POLLS):
        try:
            resp = session.post(
                f'{DELUGE_URL}/json',
                json={'method': 'core.get_torrent_status',
                      'params': [torrent_hash, ['state', 'progress']], 'id': 12},
                timeout=10,
            )
            resp.raise_for_status()
            st = resp.json().get('result') or {}
        except Exception:
            st = {}
        state = st.get('state')
        if state == 'Error':
            return False
        if state and state not in ('Checking', 'Moving') and (st.get('progress') or 0) >= 100:
            return True
        sleep(poll_seconds)
    return False


def evict_library_rar_pack(torrent_hash, dry_run=True, info=None, cache=None, contents=None,
                           stat=os.stat, sleep=time.sleep):
    """Extract the episodes Sonarr lacks from a library season-pack RAR torrent
    (volumes kept), then label it superseded and move it to SEEDING_DIR so the
    volumes seed from Just4Seeding while the extracted episodes stay in the
    library. Refuses unless the move is a same-filesystem rename. HnR/seed-floor
    guards, supersede_torrent and remove_torrent are not involved; the torrent
    is reaped by cleanup_superseded after SEED_DAYS. Dry run changes nothing.
    -> {'ok': bool, 'dry_run': bool, 'plan': {...}, 'steps': [...], 'error': str}"""
    if info is None:
        info = _torrent_pack_info(torrent_hash)
    if not info:
        return {'ok': False, 'dry_run': dry_run, 'error': 'torrent not found'}
    plan = plan_rar_pack(torrent_hash, info, cache, contents, stat)
    res = {'ok': plan['action'] == 'evict', 'dry_run': dry_run, 'plan': plan, 'steps': []}
    if plan['action'] != 'evict':
        res['error'] = plan['reason']
        return res
    if dry_run:
        return res
    if not plan['same_filesystem']:
        res['ok'] = False
        res['error'] = (f'{SEEDING_DIR} is not on the same filesystem as the library; '
                        'refusing (a move would copy the whole pack)')
        return res
    extracted = []
    for item in plan['extract']:
        ex = rar_extract.extract(item['set'], keep_volumes=True, only=item['files'])
        if not ex.get('ok'):
            res['ok'] = False
            res['error'] = f'extract failed: {ex.get("error")}'
            return res
        extracted += ex['files']
        res['steps'].append(f'extracted {len(ex["files"])} file(s)')
    first_local = plan['extract'][0]['set']['first'] if plan['extract'] else _deluge_to_local(
        posixpath.join(info['save_path'], info.get('name') or ''))
    note = _rescan_arr_for(first_local)
    res['steps'].append(f'rescan: {note}')
    if not all(os.path.isfile(p) for p in extracted):
        res['ok'] = False
        res['error'] = 'an extracted episode is missing from the library; torrent not moved'
        return res
    set_torrent_label(torrent_hash, SUPERSEDED_LABEL)
    res['steps'].append('labeled superseded')
    if not move_torrent_storage(torrent_hash, SEEDING_DIR):
        # Put the old label back so cleanup_superseded never reaps a torrent
        # that is still sitting in the library.
        try:
            set_torrent_label(torrent_hash, info.get('label') or '')
        except Exception as e:
            log.warning(f'rar-pack-evict: label revert failed for {torrent_hash}: {e}')
        res['ok'] = False
        res['error'] = 'move refused; label restored'
        return res
    res['steps'].append(f'moved to {SEEDING_DIR}')
    # Deluge's move_storage is async: save_path only changes once the move
    # completes, so poll instead of reading it once.
    sp = None
    for _ in range(RAR_PACK_SETTLE_POLLS):
        sp = _torrent_save_path(torrent_hash)
        if sp and posixpath.normpath(sp) == posixpath.normpath(SEEDING_DIR):
            break
        sleep(5)
    if not sp or posixpath.normpath(sp) != posixpath.normpath(SEEDING_DIR):
        res['ok'] = False
        res['error'] = f'torrent save_path is {sp!r} after the move'
        return res
    if not all(os.path.isfile(p) for p in extracted):
        res['ok'] = False
        res['error'] = 'an extracted episode vanished from the library after the move'
        return res
    deluge_force_recheck(torrent_hash)
    if not _wait_rar_pack_settled(torrent_hash, sleep=sleep):
        res['ok'] = False
        res['error'] = 'torrent did not recheck to 100% after the move'
        return res
    res['steps'].append('recheck ok')
    res['steps'].append(f'rescan: {_rescan_arr_for(first_local)}')
    record_activity('rar-pack-evict', f'{plan["name"]}: {len(extracted)} episode file(s) extracted, torrent moved to {SEEDING_DIR}')
    return res


def process_rar_queue():
    """Unpack or delete queued library RAR sets one by one (rar_set_action
    decides, fresh, per set). Sets a live torrent owns again are left for
    later; firm no's are parked as 'skipped'; failures are retried up to
    MAX_ATTEMPTS, then parked as 'failed' for a human (GET /rar-extract-queue)."""
    if not _rar_run_lock.acquire(blocking=False):
        return {'ok': False, 'error': 'already running'}
    done, failed, skipped = [], [], []
    try:
        with _rar_queue_lock:
            pending = [e for e in rar_extract.load_queue(RAR_QUEUE_PATH)
                       if e.get('status') not in ('failed', 'skipped')]
        if not pending:
            return {'ok': True, 'done': [], 'failed': [], 'skipped': []}
        deluge_login()
        owned = _owned_local_paths()
        cache = {}
        for e in pending:
            if any(posixpath.normpath(v) in owned for v in e.get('volumes') or []):
                log.info(f'[rar] {e["first"]} is owned by a live torrent again; skipped')
                continue
            dec = rar_set_action(e, cache)
            act = dec['action']
            if act == 'skip':
                with _rar_queue_lock:
                    q = rar_extract.load_queue(RAR_QUEUE_PATH)
                    for x in q:
                        if x.get('first') == e['first']:
                            x['status'], x['error'] = 'skipped', dec['reason']
                    rar_extract.save_queue(RAR_QUEUE_PATH, q)
                log.info(f'[rar] left {e["first"]} alone: {dec["reason"]}')
                record_activity('rar-extract', f'Left {os.path.basename(e["first"])} alone: {dec["reason"]}')
                skipped.append({'first': e['first'], 'reason': dec['reason']})
                continue
            if act == 'delete':
                res = rar_extract.delete_set(e)
            elif act == 'unpack':
                res = rar_extract.extract(e)
            else:
                res = {'ok': False, 'error': dec['reason']}
            with _rar_queue_lock:
                q = rar_extract.load_queue(RAR_QUEUE_PATH)
                cur = next((x for x in q if x.get('first') == e['first']), None)
                if res['ok']:
                    q = [x for x in q if x.get('first') != e['first']]
                elif cur is not None:
                    cur['attempts'] = cur.get('attempts', 0) + 1
                    cur['error'] = res['error']
                    if cur['attempts'] >= rar_extract.MAX_ATTEMPTS:
                        cur['status'] = 'failed'
                rar_extract.save_queue(RAR_QUEUE_PATH, q)
            if res['ok'] and act == 'delete':
                log.info(f'[rar] deleted {e["first"]} ({len(res["removed"])} file(s)): {dec["reason"]}')
                record_activity('rar-delete', f'Deleted RAR set {os.path.basename(e["first"])} '
                                              f'({len(res["removed"])} file(s)); {dec["reason"]}')
                done.append({'first': e['first'], 'action': 'delete', 'removed': len(res['removed']),
                             'reason': dec['reason']})
            elif res['ok']:
                rescan = _rescan_arr_for(e['first'])
                log.info(f'[rar] unpacked {e["first"]} -> {len(res["files"])} file(s); rescan: {rescan}')
                record_activity('rar-extract', f'Unpacked {os.path.basename(e["first"])} '
                                               f'({len(res["files"])} file(s)); {rescan or "no *arr rescan"}')
                done.append({'first': e['first'], 'action': 'unpack', 'files': res['files'], 'rescan': rescan})
            else:
                verb = {'delete': 'delete', 'unpack': 'unpack'}.get(act, 'check')
                log.warning(f'[rar] {verb} of {e["first"]} failed: {res["error"]}')
                if cur is not None and cur.get('status') == 'failed':
                    record_activity('rar-extract', f'Gave up on {e["first"]} ({verb}): {res["error"]}')
                failed.append({'first': e['first'], 'error': res['error']})
        return {'ok': True, 'done': done, 'failed': failed, 'skipped': skipped}
    except Exception as e:
        log.warning(f'[rar] queue pass aborted: {e}')
        return {'ok': False, 'error': str(e), 'done': done, 'failed': failed, 'skipped': skipped}
    finally:
        _rar_run_lock.release()


def rar_extract_scheduler():
    if not RAR_EXTRACT_ENABLED:
        log.info('Library RAR unpacking disabled (RAR_EXTRACT_ENABLED=0)')
        return
    while True:
        time.sleep(RAR_EXTRACT_INTERVAL)
        process_rar_queue()


# remove_torrent result: the seed floor blocked the removal, retry later
DEFERRED = 'deferred'
def remove_torrent(torrent_hash, remove_data=True, info=None, never_finished_ok=False, outcome=None, active_ok=False,
                   quiet_names=False):
    """never_finished_ok: explicit opt-in used only by the stuck-downloads never-complete path and the offloaded re-grab drop. It skips the
    upload-based seed floor for a torrent that never finished (is_finished False, seeding_time 0); every other
    caller keeps the floor. quiet_names: the log, activity and removal-log lines carry the hash only (no release
    name, no save path). outcome: optional dict, filled with files_deleted (bool) when the removal happens.
    active_ok: skip the active-seeding guard (a torrent that uploaded within SEED_ACTIVE_DAYS is deferred);
    for callers that must remove regardless. The guard is also skipped for a never-seeded partial and for a torrent
    the tracker reports unregistered."""
    # Pre-fetch: know the seed time before deciding anything, even for remove_data=False.
    # A field the caller left out or passed as None is unknown and is taken from Deluge.
    _i = {k: v for k, v in (info or {}).items() if v is not None}
    if info is not None or not remove_data:
        st0 = _i.get('seeding_time')
        if st0 is None or (st0 < SEED_DAYS * 86400
                           and any(k not in _i for k in ('progress', 'total_uploaded', 'is_finished'))):
            try:
                resp = session.post(
                    f'{DELUGE_URL}/json',
                    json={'method': 'core.get_torrent_status',
                          'params': [torrent_hash, ['name', 'tracker_status', 'seeding_time', 'save_path', 'progress', 'total_uploaded', 'is_finished', 'time_since_upload', 'label']], 'id': 9},
                    timeout=10,
                )
                resp.raise_for_status()
                fetched = resp.json().get('result') or {}
                info = {**fetched, **_i}  # caller values win
            except Exception as e:
                log.warning(f'{torrent_hash}: status fetch failed ({type(e).__name__}); keeping provided info'); info = info or {}  # noqa: E702

    if remove_data:
        if info is None:
            try:
                resp = session.post(
                    f'{DELUGE_URL}/json',
                    json={'method': 'core.get_torrent_status',
                          'params': [torrent_hash, ['name', 'tracker_status', 'seeding_time', 'save_path', 'progress', 'total_uploaded', 'is_finished', 'time_since_upload', 'label']], 'id': 8},
                    timeout=10,
                )
                resp.raise_for_status()
                info = (resp.json().get('result') or {})
            except Exception as e:
                log.warning(f'{torrent_hash}: status fetch failed ({type(e).__name__}); assuming still registered — keeping files'); info = {}  # noqa: E702
        else:
            # Caller passed info without a save_path (missing or None) — fetch it.
            if not info.get('save_path'):
                sp = _torrent_save_path(torrent_hash)
                if sp is not None:
                    info = {**info, 'save_path': sp}
    # Keep-label guard: a torrent on a never-remove label (default: adult) is never removed, by any path and for
    # any reason (active_ok, unregistered and never-seeded do not exempt it). An unknown label defers.
    _extra = False
    if info.get('label') is None:
        try:
            resp = session.post(
                f'{DELUGE_URL}/json',
                json={'method': 'core.get_torrent_status',
                      'params': [torrent_hash, ['label', 'time_since_upload', 'total_uploaded', 'tracker_status']], 'id': 11},
                timeout=10,
            )
            resp.raise_for_status()
            fetched = {k: v for k, v in (resp.json().get('result') or {}).items() if v is not None}
            info = {**fetched, **{k: v for k, v in info.items() if v is not None}}
            _extra = True
        except Exception as e:
            log.warning(f'Keep-label guard {torrent_hash}: label fetch failed ({type(e).__name__}) - removal deferred')
            record_activity('keep-label', f'torrent {torrent_hash} deferred - label unknown')
            return DEFERRED
        if info.get('label') is None:
            # No label key in the reply (Label plugin off, odd reply): unknown is not "no label"
            log.warning(f'Keep-label guard {torrent_hash}: label missing from the status reply - removal deferred')
            record_activity('keep-label', f'torrent {torrent_hash} deferred - label unknown')
            return DEFERRED
    if str(info.get('label') or '').strip().lower() in _seed_activity_cfg()['keep_labels']:
        log.warning(f'Keep-label guard {torrent_hash}: label is on the never-remove list - removal deferred')
        record_activity('keep-label', f'torrent {torrent_hash} deferred - never-remove label')
        return DEFERRED
    # Seed floor: no removal path may drop the entry before SEED_DAYS days of seeding.
    # Unknown seed time defers. Only a provably never-seeded partial download is exempt:
    # every field must be known, so a missing upload count or progress is not "never".
    st = info.get('seeding_time')
    progress = info.get('progress')
    never = (st == 0 and info.get('total_uploaded') == 0 and info.get('is_finished') is False
             and isinstance(progress, (int, float)) and progress < 100)
    if never_finished_ok and st == 0 and info.get('is_finished') is False:
        never = True
    if st is None or (st < SEED_DAYS * 86400 and not never):
        named = '' if quiet_names else f' ({info.get("name")})'
        days = 'unknown' if st is None else f'{round(st / 86400, 1)}d'
        log.warning(f'Seed floor {torrent_hash}{named}: seeded {days} < {SEED_DAYS}d - removal deferred')
        record_activity('seed-floor', f'torrent {torrent_hash}{named} deferred - seeded {days} < {SEED_DAYS}d')
        return DEFERRED

    # Active-seeding guard: past the floor, a torrent that uploaded within SEED_ACTIVE_DAYS stays. Deluge reports
    # time_since_upload -1 for "never uploaded", which only counts as never when total_uploaded is 0 as well
    # (deluge_trim.idle_seconds); anything unknown, including a failed fetch, defers.
    if SEED_ACTIVE_DAYS > 0 and not never and not active_ok:
        if deluge_trim.idle_seconds(info) is None and not _extra and not torrent_is_unregistered(info):
            try:
                resp = session.post(
                    f'{DELUGE_URL}/json',
                    json={'method': 'core.get_torrent_status',
                          'params': [torrent_hash, ['time_since_upload', 'total_uploaded', 'tracker_status']], 'id': 10},
                    timeout=10,
                )
                resp.raise_for_status()
                fetched = {k: v for k, v in (resp.json().get('result') or {}).items() if v is not None}
                info = {**fetched, **{k: v for k, v in info.items() if v is not None}}
            except Exception as e:
                log.warning(f'{torrent_hash}: upload-activity fetch failed ({type(e).__name__})')
        idle = deluge_trim.idle_seconds(info)
        if not torrent_is_unregistered(info) and (idle is None or idle < SEED_ACTIVE_DAYS * 86400):
            ago = 'unknown' if idle is None else f'{round(idle / 86400, 1)}d'
            log.warning(f'Active seeding {torrent_hash}: last upload {ago} ago (< {SEED_ACTIVE_DAYS}d) - removal deferred')
            record_activity('seed-active', f'torrent {torrent_hash} deferred - last upload {ago} ago (< {SEED_ACTIVE_DAYS}d)')
            return DEFERRED

    if remove_data:
        # Library-seed guard: block data-delete for library paths. An unknown save_path could be a library
        # path, so it keeps the files too.
        if not isinstance(info.get('save_path'), str) or not info.get('save_path'):
            log.warning(f'Library-seed guard {torrent_hash}: save_path unknown — keeping files')
            record_activity('library-guard', f'torrent {torrent_hash} data-delete downgraded to keep-data (save_path unknown)')
            remove_data = False
        elif is_library_path(info.get('save_path')):
            shown = '' if quiet_names else f' {info["save_path"]}'
            log.warning(f'Library-seed guard {torrent_hash}: seed obligation skipped (library{shown}) — keeping files')
            record_activity('library-guard',
                            f'torrent {torrent_hash} data-delete downgraded to keep-data (library save_path{shown})')
            remove_data = False

    samples, rsets = ([], []) if remove_data else _keep_data_cleanup_plan(torrent_hash)
    resp = session.post(
        f'{DELUGE_URL}/json',
        json={'method': 'core.remove_torrent', 'params': [torrent_hash, remove_data], 'id': 7},
        timeout=30
    )
    resp.raise_for_status()
    _invalidate_snapshot()
    if samples or rsets:
        try:
            body = resp.json() or {}
        except Exception:
            body = {}
        if body.get('error') is None and body.get('result') is not False:
            if samples:
                _delete_samples(samples, torrent_hash)
            if rsets:
                _queue_rar_sets(rsets, torrent_hash)
        else:
            log.warning(f'{torrent_hash}: Deluge did not confirm the removal; samples/rars left alone')
    if outcome is not None:
        outcome['files_deleted'] = bool(remove_data)
    log.info(f'Removed torrent {torrent_hash}' + (' and deleted files' if remove_data else ' (files left on disk)'))
    log_removal(traceback.extract_stack(limit=2)[0].name, torrent_hash, None if quiet_names else info.get('name'),
                'files deleted' if remove_data else 'files kept',
                {'remove_data': remove_data, 'seeding_days': round(st / 86400, 1), 'seeding_time_s': st})
    return True

ALL_TORRENT_FIELDS = ['name', 'label', 'save_path', 'seeding_time', 'active_time', 'is_finished', 'progress', 'state', 'total_uploaded', 'total_seeds', 'tracker_status']
DELUGE_BULK_TIMEOUT = 45   # all-torrent pulls on a ~1700-torrent client are slow; don't abandon them early
SNAPSHOT_TTL = 90          # seconds a get_all_torrents snapshot may be reused
_snapshot_clock = time.time
_snapshots = {}            # frozenset(fields) -> (taken_at, {hash: status})
_snapshots_lock = threading.Lock()

def _invalidate_snapshot():
    with _snapshots_lock:
        _snapshots.clear()

def get_all_torrents(fields=None, force=False):
    """All-torrent status, shared across pollers for SNAPSHOT_TTL seconds. A
    snapshot holding a superset of the requested fields serves a subset. Pass
    force=True to bypass the cache (callers that act, then re-read to verify)."""
    want = frozenset(fields or ALL_TORRENT_FIELDS)
    now = _snapshot_clock()
    if not force:
        with _snapshots_lock:
            for have, (taken, result) in _snapshots.items():
                if want <= have and now - taken < SNAPSHOT_TTL:
                    return {h: dict(t) for h, t in result.items()}
    resp = session.post(
        f'{DELUGE_URL}/json',
        json={
            'method': 'core.get_torrents_status',
            'params': [{}, list(fields or ALL_TORRENT_FIELDS)],
            'id': 6
        },
        timeout=DELUGE_BULK_TIMEOUT
    )
    resp.raise_for_status()
    result = resp.json().get('result', {})
    with _snapshots_lock:
        _snapshots[want] = (now, {h: dict(t) for h, t in result.items()})
    return result

# ── Hit-and-run protection ───────────────────────────────────────────────────

# Phrases a tracker uses to say a torrent is no longer in its database. Once
# that's true the torrent can't accrue seeding credit and can't cause a
# hit-and-run, so deleting it is free. Until then it can, whatever else is
# true about it.
UNREGISTERED_MARKERS = (
    'unregistered',
    'not registered',
    'torrent not found',
    'infohash not found',
    'info hash not found',
    'hash not found',
    'torrent does not exist',
    'torrent deleted',
)


def torrent_is_unregistered(info):
    """True only when the tracker has affirmatively said it doesn't know this
    torrent. Unknown / empty / transient-error statuses return False: the
    fail-safe direction is 'keep seeding', because the cost of being wrong is
    a hit-and-run on the tracker and the cost of being right late is disk."""
    status = (info.get('tracker_status') or '').lower()
    if UNREGISTERED_ACCOUNT_RE.search(status):
        return False
    return any(marker in status for marker in UNREGISTERED_MARKERS)


# Account-level errors use the same words ("Unregistered passkey", "User not registered", "IP not
# registered"). They hit every torrent on that tracker and say nothing about the torrent, so they
# never count as dead (fail-safe: keep seeding).
UNREGISTERED_ACCOUNT_RE = re.compile(r'\b(passkey|torrent_pass|authkey|user|account|ip|device|client)\b')


def should_supersede_candidate(info):
    """Pure decision: may dedup_via_radarr relabel this candidate superseded?

    A torrent the tracker has ALREADY unregistered can no longer accrue
    seeding credit -- there is nothing left to seed and no hit-and-run risk,
    so relabeling it "superseded" (and moving it into the seed dir) is pure
    damage. Skip it: leave the label alone and let cleanup/hard-delete paths
    handle its fate. Fail-safe toward 'may supersede' on unknown/empty status,
    mirroring torrent_is_unregistered's direction of caution."""
    if not isinstance(info, dict):
        return True
    return not torrent_is_unregistered(info)


def should_hard_delete_on_upgrade(info, same_group):
    """True only when deleting a superseded torrent's DATA outright is safe:
    same release group AND the tracker has unregistered it AND its seed
    obligation is met (seeding_time >= SEED_DAYS * 86400 seconds). Otherwise the
    caller MUST soft-supersede (keep seeding) — a private tracker routinely
    unregisters a superseded torrent the moment the repack is posted while still
    enforcing its minimum seed time (The Diplomat S03E02, deleted same-day
    2026-09-01 -> hit-and-run). 'unregistered' != 'seed obligation waived'."""
    if not same_group:
        return False
    if not torrent_is_unregistered(info):
        return False
    return (info.get('seeding_time') or 0) >= SEED_DAYS * 86400


# ── Matching helpers ─────────────────────────────────────────────────────────

def torrent_matches_any_title(torrent_name, title_variants):
    """Check if every word of a variant appears as a whole word in the
    torrent name. Substring matching is dangerous: title "21" matched
    "2160p", title "X" matched "x265", title "It" matched every "it" in
    every filename. Word-based matching kills that class of false positive.

    Requires ALL words of the variant to be present as separate tokens.
    Also requires the variant to contain at least one word of ≥3 chars —
    otherwise short/ambiguous variants like "2" (Radarr sometimes lists a
    lone digit as an alt title for sequels) match every torrent whose
    name contains that digit as a token."""
    name_words = set(re.findall(r'[a-z0-9]+', torrent_name.lower().replace("'", "")))
    for variant in title_variants:
        v_words = re.findall(r'[a-z0-9]+', variant.lower().replace("'", ""))
        if not v_words:
            continue
        if max(len(w) for w in v_words) < 3:
            continue
        if all(w in name_words for w in v_words):
            return True
    return False

def find_new_torrent_hash(new_filename, torrents):
    """Find the new torrent by exact filename match."""
    new_name = new_filename.lower()
    for torrent_hash, info in torrents.items():
        if torrent_matches_any_title(new_name, [info.get('name', '')]):
            log.info(f'Identified new torrent: {torrent_hash} - {info.get("name")}')
            return torrent_hash
    return None

def find_season_pack_hash(title_variants, season_term, torrents):
    """Find season pack torrent — matches title variants + season but no episode number."""
    for torrent_hash, info in torrents.items():
        name = info.get('name', '')
        if (torrent_matches_any_title(name, title_variants) and
                season_term.lower() in name.lower() and
                not EPISODE_RE.search(name)):
            log.info(f'Identified season pack: {torrent_hash} - {name}')
            return torrent_hash
    return None

def is_proper_repack(filename):
    return bool(PROPER_REPACK_RE.search(filename))

# Trailing release-group token, e.g. "...WEB.H264-GROUP" -> "GROUP". Strips a
# trailing tracker/site tag in brackets first (e.g. "-GROUP[TGx]") so that
# doesn't get mistaken for the group. Exact-match only, no fuzzy comparison —
# a false "same group" match is the only dangerous direction here (wrong
# delete), so when the group can't be confidently determined this returns
# None and the caller falls back to the safe supersede path.
RELEASE_GROUP_RE = re.compile(r'-([A-Za-z0-9]+)$')

def extract_release_group(name):
    if not name:
        return None
    stripped = re.sub(r'(\[[^\]]*\])+$', '', name).strip()
    m = RELEASE_GROUP_RE.search(stripped)
    return m.group(1).lower() if m else None

# ── Cleanup ──────────────────────────────────────────────────────────────────

def cleanup_superseded():
    log.info(f'Running daily cleanup of superseded torrents older than {SEED_DAYS} days...')
    try:
        deluge_login()
        torrents = get_all_torrents()
        if not torrents:
            log.warning("Cleanup: no torrents returned from Deluge, skipping")
            return
        threshold_seconds = SEED_DAYS * 86400
        # Mount-health gate for the orphan reaper below: if the shfs mount
        # dropped, EVERY torrent reads 0% and looks like an orphan — the exact
        # 54-errored mount-race signature. Only reap 0%-no-data orphans when at
        # least one torrent clearly has data (mount is up); otherwise skip the
        # orphan path this cycle and let the mount recover.
        mount_healthy = any((i.get('progress') or 0) > 0 for i in torrents.values())
        removed = 0
        for torrent_hash, info in torrents.items():
            if info.get('label') != SUPERSEDED_LABEL:
                continue
            if info.get('seeding_time', 0) >= threshold_seconds:
                log.info(f'Cleanup: removing {info.get("name")} (seeded {info["seeding_time"]/86400:.1f} days)')
                r = remove_torrent(torrent_hash)
                if r != DEFERRED:
                    removed += 1
                continue
            # Orphan reaper: a superseded torrent stuck at 0% with no data on
            # disk never accrues seeding_time, so the seed-window gate above can
            # NEVER reap it — it piles up forever (the 40 paused-0% orphans from
            # the pre-hardlink supersede-after-delete bug). It owes no seed
            # obligation (you can't hit-and-run on data you don't have), so it's
            # safe to drop. remove_data=False so a transient mount-race false 0%
            # can never delete real files; a true orphan has no files to leave.
            if mount_healthy and (info.get('progress') or 0) == 0 \
                    and not _torrent_has_local_data(torrent_hash):
                log.info(f'Cleanup: removing 0% superseded orphan {info.get("name")} '
                         f'(no local data — would never meet the seed window)')
                r = remove_torrent(torrent_hash, remove_data=False)
                if r == DEFERRED:
                    continue
                record_activity('cleanup',
                                f'Removed superseded orphan "{info.get("name")}" (no data on disk)')
                removed += 1
        log.info(f'Cleanup complete: removed {removed} superseded torrents')
        if removed:
            record_activity('cleanup', f'Removed {removed} superseded torrent(s) past the {SEED_DAYS}-day seed window')
    except Exception as e:
        log.error(f'Cleanup failed: {e}')

PURGE_QUEUED_MAX_BATCH = 5

def queued_superseded_targets(torrents):
    """Superseded torrents sitting in Deluge's own 'Queued' state that are safe
    to purge. Deluge reports 0% progress for a Queued torrent even when it was
    seeded earlier, so progress is NOT a criterion: a Queued torrent is
    purge-eligible only if it never started (seeding_time, active_time and
    total_uploaded all 0 and not is_finished) or its seed obligation is met
    (seeding_time >= SEED_DAYS * 86400). A target's seeding_time stays None
    when the snapshot did not carry it, so remove_torrent fetches the real
    value before its seed floor decides. Shared by the
    /purge-unstarted-superseded route and the post-import sweep."""
    def _never_started(info):
        """Return True when the torrent has never started seeding."""
        return (info.get('seeding_time') or 0) == 0 and \
               (info.get('active_time') or 0) == 0 and \
               (info.get('total_uploaded') or 0) == 0 and \
               not info.get('is_finished')
    return [
        {'hash': h, 'name': info.get('name'), 'progress': info.get('progress'), 'state': info.get('state'), 'seeding_time': info.get('seeding_time')}
        for h, info in torrents.items()
        if info.get('label') == SUPERSEDED_LABEL and info.get('state') == 'Queued'
        and (_never_started(info) or (info.get('seeding_time') or 0) >= SEED_DAYS * 86400)
    ]

def purge_queued_superseded(targets):
    if len(targets) > PURGE_QUEUED_MAX_BATCH:
        log.warning(f'purge: batch of {len(targets)} exceeds cap, skipping')
        arr_health._escalate('purge-guard', 'policy', 'purge-batch-over-cap', b'batch over cap', 'purge_queued_superseded')
        return 0, []
    removed, failed = 0, []
    for t in targets:
        try:
            r = remove_torrent(t['hash'], info={'name': t.get('name'), 'seeding_time': t.get('seeding_time')})  # None: Deluge's value is used
            if r != DEFERRED:
                removed += 1
        except Exception as e:
            failed.append({'hash': t['hash'], 'error': str(e)})
    return removed, failed

def cleanup_scheduler():
    while True:
        cleanup_superseded()
        cleanup_radarr_queue_dupes()
        cleanup_sonarr_queue_dupes()
        dedup_via_radarr()
        dedup_via_sonarr()
        try:
            plex_dupe_fix_daily()
        except Exception as e:  # noqa: BLE001
            log.warning(f'plex dupe fix daily crashed: {e}')
        _plex_stale_sweep_safe()
        cleanup_unpacked_torrents()
        time.sleep(86400)


# ── Radarr/Sonarr → Deluge dedup ─────────────────────────────────────────────
# For each *arr movie/series with a tracked file, sweep Deluge for torrents
# that match the title but aren't the tracked file. Relabel those extras as
# 'superseded' so the existing cleanup_superseded pass removes them after
# SEED_DAYS. This is what cleans up the pile-of-dupes from the pre-fix era.

def _extract_year(text):
    """Pull a 4-digit release year (1900-2099) from a torrent or file name.
    Returns int or None. Uses word-boundary lookarounds so we don't hit
    parts of a larger number."""
    if not text:
        return None
    m = re.search(r'(?<!\d)(19\d{2}|20\d{2})(?!\d)', text)
    return int(m.group(1)) if m else None

def _strip_release_ext(s):
    for ext in ('.mkv', '.mp4', '.avi'):
        if s.endswith(ext):
            return s[:-len(ext)]
    return s

# Containment matching is only meaningful when BOTH sides are substantial.
# Confirmed live 2026-08-23: with no floor on the *entry* side, `_find_torrent_data`
# walked into macOS app bundles and matched two-letter locale directories against
# release names -- `en` inside "Halloween.Ends", `vi` inside "DoVi", `de` inside
# "Deepwater", `ms` inside "Backrooms". It proposed relinking eight UHD torrents to
# FileZilla's and CHIRP's locale folders and reported `missing: 0`, when in fact
# none of those torrents had any data on disk at all. The old `len(stem) >= 20`
# guard measured only the torrent name, which is always long, so it never fired.
_MIN_CONTAINMENT_LEN = 20

def _torrent_name_matches_file(torrent_name, tracked_relative_path):
    """True if the torrent name looks like the tracked file (fuzzy match on
    name minus extension). Radarr's relativePath is like 'Movie 2022...mkv';
    the Deluge torrent name may lack the extension or match exactly.

    An exact stem match always counts. Containment in either direction requires
    both sides to be at least _MIN_CONTAINMENT_LEN characters, so a short
    directory or file name can never match an arbitrary release."""
    if not tracked_relative_path:
        return False
    name = _strip_release_ext(torrent_name.lower())
    tracked = _strip_release_ext(tracked_relative_path.lower())
    if name == tracked:
        return True
    if len(name) < _MIN_CONTAINMENT_LEN or len(tracked) < _MIN_CONTAINMENT_LEN:
        return False
    return tracked in name or name in tracked

def _sonarr_series_imported_download_ids(series_id):
    """Set of lowercase downloadIds Sonarr has actually imported for this
    series, across all episodes — unambiguous keepers regardless of
    filename. Needed because Sonarr renames imported files to its own
    naming scheme, which often doesn't fuzzy-match the raw release name
    at all (confirmed live 2026-07-30: House of the Dragon S03E06 —
    filename matching against episodefile.relativePath never matched any
    of 3 duplicate torrents, so they never even formed a comparison group).
    eventType=3 is DownloadFolderImported (NzbDrone.Core.History.
    EpisodeHistoryEventType), confirmed against Sonarr's own source."""
    try:
        r = requests.get(
            f'{SONARR_URL}/api/v3/history/series',
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'seriesId': series_id, 'eventType': 3},
            timeout=15,
        )
        r.raise_for_status()
        return {(e.get('downloadId') or '').lower() for e in r.json() if e.get('downloadId')}
    except Exception as e:
        log.warning(f'Sonarr history lookup failed for series {series_id}: {e}')
        return set()

def _sonarr_keeper_pack_info(series_id):
    """Ask Sonarr which download is the CURRENT keeper for each episode (the
    MOST-RECENT DownloadFolderImported per episodeId, eventType=3) and derive
    the two facts the season-pack ⇄ singles decision needs:

      keeper_ids          — set of lowercase downloadIds that are the current
                            keeper for at least one episode. A single whose OWN
                            downloadId is in here is the live file for its
                            episode (e.g. a repack imported AFTER a pack) and
                            must be spared.
      keeper_pack_seasons — set of season numbers whose current keeper is a
                            season pack / multi-episode file.

    How a pack is detected: a season-pack import records a DownloadFolderImported
    event for EACH episode it delivered, all sharing the SAME downloadId, so the
    keeper downloadId for those episodes covers >= 2 episodes. A single covers
    exactly one. (The event's sourceTitle can NOT be used — Sonarr writes a
    per-episode SxxExx sourceTitle even for a pack import, confirmed live on The
    Agency S02 where all ten events carry the pack's downloadId but per-episode
    S02Exx titles.) A 2-parter multi-ep file trips the same >=2 rule, which is
    fine: it too legitimately replaced the singles for the episodes it covers.

    Coverage is derived from Sonarr's history, NOT from a Deluge torrent, on
    purpose: the pack is the authoritative keeper even when its own torrent is
    gone from the sonarr-labeled set — the real The Agency case (pack imported,
    pack torrent absent, ten singles still seeding). Distinct from
    _sonarr_series_imported_download_ids (flat historical set), which still
    contains the OLD singles a pack replaced and so cannot be used here."""
    try:
        r = requests.get(
            f'{SONARR_URL}/api/v3/history/series',
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'seriesId': series_id, 'eventType': 3},
            timeout=15,
        )
        r.raise_for_status()
        latest = {}  # episodeId -> (date_str, downloadId_lower)
        for e in r.json():
            did = (e.get('downloadId') or '').lower()
            if not did:
                continue
            ep_id = e.get('episodeId')
            date = e.get('date') or ''
            prev = latest.get(ep_id)
            if prev is None or date >= prev[0]:
                latest[ep_id] = (date, did)
        keeper_ids = {did for _, did in latest.values()}
        # Count episodes each keeper downloadId currently holds; a pack holds >=2.
        ep_count = {}
        for _, did in latest.values():
            ep_count[did] = ep_count.get(did, 0) + 1
        pack_dids = {did for did, n in ep_count.items() if n >= 2}
        if not pack_dids:
            return keeper_ids, set()
        # Map episodeId -> seasonNumber to name the pack-kept seasons.
        ep_season = {}
        try:
            er = requests.get(
                f'{SONARR_URL}/api/v3/episode',
                headers={'X-Api-Key': SONARR_API_KEY},
                params={'seriesId': series_id},
                timeout=20,
            )
            er.raise_for_status()
            ep_season = {ep.get('id'): ep.get('seasonNumber') for ep in er.json()}
        except Exception as ee:
            log.warning(f'Sonarr episode lookup failed for series {series_id}: {ee}')
            return keeper_ids, set()
        keeper_pack_seasons = set()
        for ep_id, (_, did) in latest.items():
            if did in pack_dids:
                season = ep_season.get(ep_id)
                if season is not None:
                    keeper_pack_seasons.add(int(season))
        return keeper_ids, keeper_pack_seasons
    except Exception as e:
        log.warning(f'Sonarr keeper lookup failed for series {series_id}: {e}')
        return set(), set()

def _sonarr_keeper_single_seasons(series_id):
    """Ask Sonarr which download is the CURRENT keeper for each episode (the
    MOST-RECENT DownloadFolderImported per episodeId, eventType=3) and return
    the set of season numbers whose current keeper is a SINGLE — i.e. a
    downloadId that covers EXACTLY ONE episode.

    Mirror of _sonarr_keeper_pack_info with the pack rule inverted: there a
    keeper downloadId covering >= 2 episodes means "pack kept this season";
    here a keeper downloadId covering exactly one episode is POSITIVE evidence
    that Sonarr keeps this season via singles (each episode imported by its own
    single-episode import). That positive evidence is what lets the inverse
    supersede pass safely touch a redundant season-PACK torrent: a season with
    NO single keepers may simply have nothing imported at all, in which case
    the pack could be the ONLY copy and must never be touched.

    Same history+episode fetch pattern as _sonarr_keeper_pack_info (latest per
    episodeId from /api/v3/history/series eventType=3, then /api/v3/episode for
    episodeId -> seasonNumber). Blank downloadIds are skipped. Returns set() on
    any failure — fail safe: no evidence of single keepers means the caller
    selects nothing."""
    try:
        r = requests.get(
            f'{SONARR_URL}/api/v3/history/series',
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'seriesId': series_id, 'eventType': 3},
            timeout=15,
        )
        r.raise_for_status()
        latest = {}  # episodeId -> (date_str, downloadId_lower)
        for e in r.json():
            did = (e.get('downloadId') or '').lower()
            if not did:
                continue
            ep_id = e.get('episodeId')
            date = e.get('date') or ''
            prev = latest.get(ep_id)
            if prev is None or date >= prev[0]:
                latest[ep_id] = (date, did)
        if not latest:
            return set()
        # Count episodes each keeper downloadId currently holds; a single holds exactly 1.
        ep_count = {}
        for _, did in latest.values():
            ep_count[did] = ep_count.get(did, 0) + 1
        single_dids = {did for did, n in ep_count.items() if n == 1}
        if not single_dids:
            return set()
        # Map episodeId -> seasonNumber to name the single-kept seasons.
        er = requests.get(
            f'{SONARR_URL}/api/v3/episode',
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'seriesId': series_id},
            timeout=20,
        )
        er.raise_for_status()
        ep_season = {ep.get('id'): ep.get('seasonNumber') for ep in er.json()}
        seasons = set()
        for ep_id, (_, did) in latest.items():
            if did in single_dids:
                season = ep_season.get(ep_id)
                if season is not None:
                    seasons.add(int(season))
        return seasons
    except Exception as e:
        log.warning(f'Sonarr keeper-single lookup failed for series {series_id}: {e}')
        return set()

def _sonarr_latest_keeper_by_episode_key(series_id):
    """Map each episode of this series to the downloadId Sonarr most recently
    imported for it — { "S04E03": "<downloadId lowercased>", ... }.

    Same "latest per episodeId" logic as _sonarr_keeper_pack_info (GET
    /api/v3/history/series with eventType=3, keep the row with max `date` per
    episodeId, downloadId lowercased, blank downloadIds skipped), but keyed by
    SxxExx instead of downloadId. This is what lets dedup_via_sonarr's
    per-episode pass pick a keeper when an episode was imported twice (an
    upgrade): the flat set from _sonarr_series_imported_download_ids contains
    BOTH downloads and can't choose between them, but the latest import is
    unambiguous.

    Returns {} on any failure — fail safe: the caller falls back to its
    existing history/filename keeper logic."""
    try:
        r = requests.get(
            f'{SONARR_URL}/api/v3/history/series',
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'seriesId': series_id, 'eventType': 3},
            timeout=15,
        )
        r.raise_for_status()
        latest = {}  # episodeId -> (date_str, downloadId_lower)
        for e in r.json():
            did = (e.get('downloadId') or '').lower()
            if not did:
                continue
            ep_id = e.get('episodeId')
            date = e.get('date') or ''
            prev = latest.get(ep_id)
            if prev is None or date >= prev[0]:
                latest[ep_id] = (date, did)
        if not latest:
            return {}
        er = requests.get(
            f'{SONARR_URL}/api/v3/episode',
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'seriesId': series_id},
            timeout=20,
        )
        er.raise_for_status()
        out = {}
        for ep in er.json():
            did = latest.get(ep.get('id'))
            if not did:
                continue
            season = ep.get('seasonNumber')
            number = ep.get('episodeNumber')
            if season is None or number is None:
                continue
            out[f'S{int(season):02d}E{int(number):02d}'] = did[1]
        return out
    except Exception as e:
        log.warning(f'Sonarr latest-keeper lookup failed for series {series_id}: {e}')
        return {}

def _sonarr_latest_source_title_by_episode_key(series_id):
    """Map each episode of this series to the sourceTitle Sonarr most recently
    imported for it — { "S10E08": "<sourceTitle>", ... }.

    Mirror of _sonarr_latest_keeper_by_episode_key with ONE difference: keep
    the newest import's `sourceTitle` per episode REGARDLESS of a blank
    downloadId. That is the whole point — Sonarr history events carry
    sourceTitle (the raw release name) even when downloadId is blank, and
    those rows are exactly the ones _sonarr_latest_keeper_by_episode_key
    drops (confirmed live: MAFS UK S10E08). Same "latest per episodeId"
    logic: GET /api/v3/history/series with eventType=3, keep the row with max
    `date` per episodeId, then map episodeId → SxxExx via /api/v3/episode.

    Returns {} on any failure — fail safe: the caller falls back to its
    existing history/filename keeper logic."""
    try:
        r = requests.get(
            f'{SONARR_URL}/api/v3/history/series',
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'seriesId': series_id, 'eventType': 3},
            timeout=15,
        )
        r.raise_for_status()
        latest = {}  # episodeId -> (date_str, sourceTitle)
        for e in r.json():
            st = e.get('sourceTitle')
            if not isinstance(st, str) or not st:
                continue
            ep_id = e.get('episodeId')
            date = e.get('date') or ''
            prev = latest.get(ep_id)
            if prev is None or date >= prev[0]:
                latest[ep_id] = (date, st)
        if not latest:
            return {}
        er = requests.get(
            f'{SONARR_URL}/api/v3/episode',
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'seriesId': series_id},
            timeout=20,
        )
        er.raise_for_status()
        out = {}
        for ep in er.json():
            st = latest.get(ep.get('id'))
            if not st:
                continue
            season = ep.get('seasonNumber')
            number = ep.get('episodeNumber')
            if season is None or number is None:
                continue
            out[f'S{int(season):02d}E{int(number):02d}'] = st[1]
        return out
    except Exception as e:
        log.warning(f'Sonarr latest-sourceTitle lookup failed for series {series_id}: {e}')
        return {}

def _radarr_last_imported_download_id(movie_id):
    """Ask Radarr for the most recent successful import for a movie —
    that's Radarr's chosen keeper, and its downloadId maps to a Deluge
    hash. Returns lowercase hash str or None."""
    try:
        r = requests.get(
            f'{RADARR_URL}/api/v3/history/movie',
            headers={'X-Api-Key': RADARR_API_KEY},
            params={'movieId': movie_id, 'eventType': 'downloadFolderImported'},
            timeout=15,
        )
        r.raise_for_status()
        # Response is a list; take the most recent import event.
        events = r.json()
        if not events:
            return None
        # Sort by date desc if not already
        events.sort(key=lambda e: e.get('date', ''), reverse=True)
        for e in events:
            did = (e.get('downloadId') or '').lower()
            if did:
                return did
        return None
    except Exception as e:
        log.warning(f'Radarr history lookup failed for movie {movie_id}: {e}')
        return None

def _radarr_last_imported_source_title(movie_id):
    """Ask Radarr for the most recent successful import's sourceTitle —
    the raw release name of the file Radarr actually kept. Unlike
    `_radarr_last_imported_download_id`, this returns the newest event's
    `sourceTitle` REGARDLESS of a blank downloadId (blank-downloadId imports
    are exactly the case that needs it). Returns str or None (no events /
    no usable sourceTitle / on any error)."""
    try:
        r = requests.get(
            f'{RADARR_URL}/api/v3/history/movie',
            headers={'X-Api-Key': RADARR_API_KEY},
            params={'movieId': movie_id, 'eventType': 'downloadFolderImported'},
            timeout=15,
        )
        r.raise_for_status()
        # Response is a list; take the most recent import event.
        events = r.json()
        if not events:
            return None
        # Sort by date desc, then take the newest event that actually has a
        # usable sourceTitle -- iterate like _radarr_last_imported_download_id
        # rather than trust events[0], whose sourceTitle can be blank/missing
        # while an older import still carries a good one (gate finding).
        events.sort(key=lambda e: e.get('date', ''), reverse=True)
        for e in events:
            st = e.get('sourceTitle')
            if isinstance(st, str) and st:
                return st
        return None
    except Exception as e:
        log.warning(f'Radarr history sourceTitle lookup failed for movie {movie_id}: {e}')
        return None

PENDING_IMPORT_GRACE_HOURS = float(os.environ.get('PENDING_IMPORT_GRACE_HOURS', '48'))


def _arr_import_pending(base_url, api_key, torrent_hash, now=None, who='Radarr'):
    """True when Radarr grabbed this torrent recently (within
    PENDING_IMPORT_GRACE_HOURS) and has recorded NO import for it yet -- i.e.
    it is a finished upgrade still waiting for Radarr to import it (the
    auto-rescue pass scans radarr/radarr-upgrade-labeled finished torrents
    every 15 minutes). dedup_via_radarr treats "complete and not the tracked
    file" as a duplicate, which is exactly what a not-yet-imported upgrade
    looks like; superseding it hides it from Radarr and from auto-rescue, so
    the upgrade can never import (Spider-Man: Brand New Day AMZN/NORDiC).
    FAIL-SAFE toward True (protect it) on any lookup error; a torrent older
    than the grace window is genuinely stuck/rejected and may be superseded."""
    try:
        r = requests.get(
            f'{base_url}/api/v3/history',
            headers={'X-Api-Key': api_key},
            params={'downloadId': torrent_hash.upper(), 'pageSize': 50},
            timeout=15,
        )
        r.raise_for_status()
        records = r.json().get('records') or []
    except Exception as e:
        log.warning(f'{who} pending-import check for {torrent_hash[:8]} failed ({e}); protecting it')
        return True
    if any(rec.get('eventType') == 'downloadFolderImported' for rec in records):
        return False
    grabs = [rec.get('date') for rec in records if rec.get('eventType') == 'grabbed' and rec.get('date')]
    if not grabs:
        return False
    try:
        import datetime
        last = datetime.datetime.fromisoformat(max(grabs).replace('Z', '+00:00'))
        now = now or datetime.datetime.now(datetime.timezone.utc)
        return (now - last) < datetime.timedelta(hours=PENDING_IMPORT_GRACE_HOURS)
    except Exception:
        return True


def _radarr_import_pending(torrent_hash, now=None):
    return _arr_import_pending(RADARR_URL, RADARR_API_KEY, torrent_hash, now=now, who='Radarr')


def _sonarr_import_pending(torrent_hash, now=None):
    """Sonarr counterpart: a finished season-pack/episode upgrade grabbed
    within PENDING_IMPORT_GRACE_HOURS with no import recorded must not be
    superseded as a 'duplicate' before Sonarr imports it."""
    return _arr_import_pending(SONARR_URL, SONARR_API_KEY, torrent_hash, now=now, who='Sonarr')



def _keeper_import_confirmed(base_url, api_key, torrent_hash):
    """Check Radarr history for a successful import of the given torrent.
    
    Returns True iff at least one record in /api/v3/history with this
    downloadId has eventType == 'downloadFolderImported'.  Fail-closed:
    any exception, HTTP error or empty hash returns False (log warning).
    """
    if not torrent_hash:
        return False
    try:
        r = requests.get(
            f'{base_url}/api/v3/history',
            headers={'X-Api-Key': api_key},
            params={'downloadId': torrent_hash.upper(), 'pageSize': 50},
            timeout=15,
        )
        r.raise_for_status()
        records = r.json().get('records') or []
    except Exception as e:
        log.warning(f'_keeper_import_confirmed lookup for {torrent_hash[:8]} failed ({e})')
        return False
    return any(rec.get('eventType') == 'downloadFolderImported' for rec in records)

def dedup_via_radarr(dry_run=False):
    log.info(f'Running Radarr → Deluge dedup pass{" (DRY RUN)" if dry_run else ""}...')
    if not RADARR_API_KEY:
        log.info('  no RADARR_API_KEY, skip')
        return
    try:
        deluge_login()
        ensure_label_exists()
        torrents = get_all_torrents(force=True)
        radarr_torrents = {h: i for h, i in torrents.items() if i.get('label') in ('radarr', RADARR_UPG_LABEL)}
        if not radarr_torrents:
            log.info('  no radarr-labeled torrents to check')
            return
        # Pull only movies with a tracked file
        r = requests.get(
            f'{RADARR_URL}/api/v3/movie',
            headers={'X-Api-Key': RADARR_API_KEY},
            timeout=30,
        )
        r.raise_for_status()
        relabeled = 0
        for movie in r.json():
            if not movie.get('hasFile'):
                continue
            tracked = ((movie.get('movieFile') or {}).get('relativePath')) or ''
            if not tracked:
                continue
            title_variants = get_radarr_movie_titles(movie['id'])
            if not title_variants:
                title_variants = {movie.get('title', '').lower()}
            movie_year = movie.get('year')
            # Match torrents against this movie. Both title AND year must
            # line up — title-only matching bled across sequels/remakes
            # (Ghostbusters '84 vs Ghostbusters II '89, Scream '96 vs
            # Scream '22, etc.). A ±1 year fudge covers release vs
            # production year drift.
            matched_hashes = []
            for h, info in radarr_torrents.items():
                name = info.get('name', '')
                if not torrent_matches_any_title(name, title_variants):
                    continue
                t_year = _extract_year(name)
                if movie_year and t_year and abs(t_year - movie_year) > 1:
                    continue
                # Still-downloading torrents can't be "superseded" — there's
                # nothing to compare against yet, and Radarr's import history
                # only ever points at the OLD file for a movie that already
                # hasFile. Without this, an in-flight upgrade grab gets
                # mislabeled superseded (and starved) before it can ever
                # finish and become the real keeper. Confirmed live 2026-08-03:
                # Avengers Infinity War + Man of Steel upgrade downloads both
                # got tagged superseded mid-transfer by this pass.
                if (info.get('progress') or 0) < 99.0:
                    continue
                matched_hashes.append(h)
            if len(matched_hashes) <= 1:
                continue
            # Safety: only relabel extras if we can identify AT LEAST ONE
            # keeper. Fast path: torrent name matches the currently-tracked
            # file. Fallback path: ask Radarr's history for the downloadId
            # of the last successful import — that hash IS the keeper by
            # definition. Only if BOTH fail do we skip the movie.
            keepers = [h for h in matched_hashes if _torrent_name_matches_file(radarr_torrents[h].get('name', ''), tracked)]
            keeper_source = 'filename-match'
            if not keepers:
                imported_hash = _radarr_last_imported_download_id(movie['id'])
                if imported_hash and imported_hash in {h.lower() for h in matched_hashes}:
                    # imported_hash is lowercase; find the matching original-case hash
                    keepers = [h for h in matched_hashes if h.lower() == imported_hash]
                    keeper_source = 'radarr-history'
            if not keepers:
                # Fallback for movies whose newest import has a blank
                # downloadId (the history lookup above drops those rows):
                # match that import's sourceTitle against the candidate
                # release names. Only fires on exactly one match; otherwise
                # we still skip rather than guess.
                st_keeper = select_episode_keeper_by_source_title(
                    matched_hashes,
                    {h: radarr_torrents[h].get('name', '') for h in matched_hashes},
                    _radarr_last_imported_source_title(movie['id']),
                )
                if st_keeper is not None:
                    keepers = [st_keeper]
                    keeper_source = 'sourceTitle'
            if not keepers:
                log.warning(f'  skip movie {movie["id"]} ({movie.get("title")}): {len(matched_hashes)} torrents matched title but no keeper identified (filename mismatch + no Radarr history) — not relabeling anything')
                continue
            log.info(f'  movie {movie["id"]} ({movie.get("title")}): keeper via {keeper_source} = {keepers[0][:12]}')
            # Only supersede losers once the keeper has actually been imported.
            if not _keeper_import_confirmed(RADARR_URL, RADARR_API_KEY, keepers[0]):
                log.warning(f'dedupe: keeper not imported, deferring (movie {movie["id"]}: {keepers[0][:12]})')
                continue
            for h in matched_hashes:
                if h in keepers:
                    continue
                name = radarr_torrents[h].get('name', '')
                if not should_supersede_candidate(radarr_torrents[h]):
                    log.info(f'  skip superseding "{name}" (tracker already unregistered it -- nothing left to seed)')
                    continue
                if _radarr_import_pending(h):
                    log.info(f'  skip superseding "{name}" (grabbed recently, not imported yet -- awaiting import)')
                    continue
                action = 'WOULD relabel' if dry_run else 'relabeling'
                log.info(f'  {action} superseded: "{name}" (movie {movie["id"]}: {movie.get("title")})')
                if not dry_run:
                    supersede_torrent(h)
                relabeled += 1
        log.info(f'Radarr dedup complete{" (DRY RUN)" if dry_run else ""}: {"would relabel" if dry_run else "relabeled"} {relabeled} superseded torrent(s)')
        if relabeled and not dry_run:
            record_activity('dedup', f'Radarr dedup: relabeled {relabeled} duplicate torrent(s) as superseded')
    except Exception as e:
        log.error(f'Radarr dedup failed: {e}')

def select_singles_superseded_by_pack(torrent_names, keeper_ids, keeper_pack_seasons):
    """Pure decision for the season-pack ⇄ singles supersede case.

    A season pack (e.g. "The.Agency.2024.S02.1080p...-Riyadh") carries no
    SxxExx token, so it never joins an episode group in dedup_via_sonarr's
    per-episode logic. Without this, the individual-episode singles the pack
    replaced (which DO carry SxxExx) each land alone in their own group of
    length 1 and are never superseded — they keep seeding forever alongside
    the pack that made them redundant.

    Args:
        torrent_names: {hash: release_name} for the series' sonarr-labeled
            torrents already filtered to progress >= 99% and title-matched.
        keeper_ids: set of lowercase downloadIds that are the CURRENT keeper for
            at least one episode (latest DownloadFolderImported per episode,
            from _sonarr_keeper_pack_info). A single whose OWN hash is in here is
            the live file for its episode and is spared. NOTE: must be the
            latest-per-episode set, NOT the flat historical set from
            _sonarr_series_imported_download_ids — an OLD single a pack replaced
            is still in the flat set and using it here would spare exactly the
            singles we must supersede.
        keeper_pack_seasons: set of season numbers whose CURRENT keeper is a
            season pack, from _sonarr_keeper_pack_info. Derived from Sonarr's
            import history (not from a Deluge torrent) so a pack that has already
            finished importing still counts even when its own torrent is no
            longer in the sonarr-labeled Deluge set — the real The Agency case.

    Returns the list of single-episode hashes that a keeper season pack covers
    and that are NOT themselves the current keeper — safe to soft-supersede.
    Strictly scoped:

      * Only seasons whose live keeper is a pack (keeper_pack_seasons) are ever
        considered; a season Sonarr still keeps via singles yields nothing.
      * Only individual-episode torrents (EPISODE_RE present) are ever selected;
        packs are never returned, so pack-vs-pack is untouched.
      * A single that is itself the current keeper for its episode is never
        selected — the REPACK caveat (a repack single imported AFTER the pack is
        the keeper for its episode and survives).
      * A season with only singles (no keeper pack) yields nothing — current
        behavior for that season is preserved exactly.
    """
    seasons = set(keeper_pack_seasons)
    if not seasons:
        return []
    keepers = {(d or '').lower() for d in keeper_ids}
    selected = []
    for h, name in torrent_names.items():
        name = name or ''
        em = EPISODE_RE.search(name)
        if not em:
            continue  # only individual-episode torrents are candidates
        season = int(em.group(0)[1:3])
        if season not in seasons:
            continue  # no covering keeper pack for this episode's season
        if h.lower() in keepers:
            continue  # this single is itself the current keeper -> never touch
        selected.append(h)
    return selected

def select_pack_superseded_by_singles(torrent_names, keeper_ids, keeper_single_seasons):
    """Pure decision for the INVERSE season-pack ⇄ singles supersede case.

    When Sonarr's current keepers for a season are the SINGLES (each episode
    kept by its own single-episode import) but a season-PACK torrent is still
    seeding in the sonarr-labeled Deluge set, that pack is redundant — it seeds
    forever because it carries no SxxExx token and so never joins an episode
    group. This selects those packs for soft-supersede.

    Args:
        torrent_names: {hash: release_name} for the series' sonarr-labeled
            torrents already filtered to progress >= 99% and title-matched.
        keeper_ids: set of lowercase downloadIds that are the CURRENT keeper for
            at least one episode (from _sonarr_keeper_pack_info). A pack whose
            OWN hash is in here is itself the live file and must be spared.
        keeper_single_seasons: set of season numbers with POSITIVE evidence of
            >= 1 single-episode current keeper, from
            _sonarr_keeper_single_seasons. This is the safety key: a season
            merely ABSENT from keeper_pack_seasons could mean nothing was
            imported for it at all (the pack might be the only copy), so we
            never touch a pack without positive single-keeper evidence.

    Returns the list of redundant season-PACK hashes — safe to soft-supersede.
    Strictly scoped:

      * A candidate is a pack iff SEASON_RE matches AND EPISODE_RE does NOT;
        individual-episode torrents are NEVER returned, so singles-vs-singles
        is untouched (that's the per-episode pass's job).
      * Only packs in seasons present in keeper_single_seasons are ever
        selected — a pack in any other season is never touched.
      * A pack that is itself the current keeper for its episodes is never
        selected.
      * Empty keeper_single_seasons -> [] (no evidence, no action).
    """
    seasons = set(keeper_single_seasons)
    if not seasons:
        return []
    keepers = {(d or '').lower() for d in keeper_ids}
    selected = []
    for h, name in torrent_names.items():
        name = name or ''
        sm = SEASON_RE.search(name)
        if not sm:
            continue  # no season token -> can't be a season pack
        if EPISODE_RE.search(name):
            continue  # individual-episode torrents are never selected here
        season = int(sm.group(1))
        if season not in seasons:
            continue  # no single-keeper evidence for this season -> may be the only copy
        if h.lower() in keepers:
            continue  # this pack is itself the current keeper -> never touch
        selected.append(h)
    return selected

def select_same_season_pack_losers(series_id, torrent_names, keeper_ids, imported_ids):
    """Pure decision for the SAME-SEASON pack-vs-pack supersede case.

    When TWO season packs for the same series+season both seed in the
    sonarr-labeled set (e.g. an x264 and an HEVC rip of S01), no other pass
    touches them: packs carry no SxxExx token so they never join a per-episode
    group, and neither pack-vs-single pass compares packs against each other —
    both keep seeding forever. This selects the lower-codec loser(s).

    Args:
        series_id: Sonarr series id (part of the grouping key; comparison is
            always scoped to one series' matched names here).
        torrent_names: {hash: release_name} for the series' sonarr-labeled
            torrents already filtered to progress >= 99% and title-matched.
        keeper_ids: set of lowercase downloadIds that are the CURRENT keeper
            (from _sonarr_keeper_pack_info). A pack whose OWN hash is in here
            is itself the live file and must be spared — even with a lower
            codec_rank than its same-season rival.
        imported_ids: flat historical import set from
            _sonarr_series_imported_download_ids; tie-break signal when two
            packs share a codec_rank (the one Sonarr actually imported wins).

    Returns the list of loser pack hashes — safe to soft-supersede. Strictly
    scoped:

      * A candidate is a pack iff SEASON_RE matches AND EPISODE_RE does NOT;
        individual-episode torrents are NEVER returned.
      * Packs are grouped into `same_season_packs` keyed by (series_id, season)
        and ONLY compared within their own key — packs in different seasons
        never compete against each other.
      * A lone pack for its series+season is the only copy and is never
        selected: it is trivially its own group's keeper, so `h != keeper`
        yields nothing for a single-pack group.
      * Keeper order within a multi-pack group: current-keeper signal first
        (a live file is spared even with a lower codec_rank), then imported
        history, then the higher codec_rank, then hash as deterministic last
        resort.
    """
    same_season_packs = {}
    for h, name in (torrent_names or {}).items():
        name = name or ''
        sm = SEASON_RE.search(name)
        if not sm:
            continue  # no season token -> can't be a season pack
        if EPISODE_RE.search(name):
            continue  # individual-episode torrents are never selected here
        same_season_packs.setdefault((series_id, int(sm.group(1))), []).append(h)
    keepers = {(d or '').lower() for d in (keeper_ids or set())}
    imported = {(d or '').lower() for d in (imported_ids or set())}
    selected = []
    for key, packs in same_season_packs.items():
        # Fail safe: with NO import evidence for any pack in the group (e.g. the
        # import events carry a blank downloadId, so keeper_ids/imported_ids are
        # empty) the winner would be decided by codec_rank/hash alone and could
        # be a pack Sonarr never imported, superseding the live copy (Slow
        # Horses S05: HONE imported, ELiTE never imported). Touch nothing.
        if not any(h.lower() in keepers or h.lower() in imported for h in packs):
            continue
        keeper = max(packs, key=lambda h: (h.lower() in keepers, h.lower() in imported, codec_rank((torrent_names or {}).get(h) or ''), h))
        selected.extend(h for h in packs if h != keeper)
    return selected

def select_episode_dupe_losers(ep_key, hashes, latest_keeper_map):
    """Given the SxxExx key, the list of torrent hashes matched to that episode,
    and {ep_key: latest_keeper_downloadId_lower}, return the hashes to supersede
    (everything that is NOT the latest-import keeper). Returns None to signal
    'cannot decide from latest-import history, fall back' when: no entry for
    ep_key, OR the latest keeper downloadId is not present exactly once among
    `hashes`. NEVER returns the keeper hash. Case-insensitive on hashes."""
    keeper_did = (latest_keeper_map or {}).get(ep_key)
    if not keeper_did:
        return None
    keeper_hashes = [h for h in hashes if h.lower() == keeper_did]
    if len(keeper_hashes) != 1:
        return None
    keeper = keeper_hashes[0]
    return [h for h in hashes if h != keeper]


def select_episode_keeper_by_source_title(hashes, torrent_names, source_title):
    """Given the candidate torrent hashes for one episode, {hash: release_name},
    and the newest import's sourceTitle for that episode (may be None), return
    the SINGLE hash whose name — extension-stripped via _strip_release_ext and
    lowercased — equals the same treatment of `source_title`.

    Returns None (fall back, never guess) when: `source_title` is falsy or not
    a string; zero hashes match; or MORE than one hash matches. Case-insensitive.
    Never raises on a non-string/None sourceTitle or a missing name entry."""
    if not isinstance(source_title, str) or not source_title:
        return None
    target = _strip_release_ext(source_title.lower())
    names = torrent_names or {}
    matches = [h for h in hashes if _strip_release_ext((names.get(h) or '').lower()) == target]
    if len(matches) != 1:
        return None
    return matches[0]


def dedup_via_sonarr(dry_run=False):
    """Sonarr → Deluge dedup pass. When dry_run is True nothing is mutated
    (no supersede_torrent, no label/move, no record_activity) — it only logs
    and RETURNS a report list of the season-pack ⇄ singles decisions it would
    make: one dict per would-be-superseded single, plus the keeper pack that
    covers it. Live-safe read-only smoketest entry."""
    report = []  # season-pack pass decisions, populated in dry_run for review
    log.info(f'Running Sonarr → Deluge dedup pass{" (DRY RUN)" if dry_run else ""}...')
    if not SONARR_API_KEY:
        log.info('  no SONARR_API_KEY, skip')
        return report
    try:
        deluge_login()
        ensure_label_exists()
        torrents = get_all_torrents(force=True)
        sonarr_torrents = {h: i for h, i in torrents.items() if i.get('label') in ('sonarr', SONARR_UPG_LABEL)}
        if not sonarr_torrents:
            log.info('  no sonarr-labeled torrents to check')
            return report
        # Sonarr episodeFile lookup: per series, gather all tracked file
        # relativePaths, then per torrent that matches the series title,
        # relabel superseded if its name doesn't correspond to any tracked file.
        r = requests.get(
            f'{SONARR_URL}/api/v3/series',
            headers={'X-Api-Key': SONARR_API_KEY},
            timeout=30,
        )
        r.raise_for_status()
        relabeled = 0
        for series in r.json():
            series_id = series['id']
            title_variants = get_sonarr_series_titles(series_id)
            if not title_variants:
                title_variants = {series.get('title', '').lower()}
            # Fetch tracked episode files
            try:
                ef = requests.get(
                    f'{SONARR_URL}/api/v3/episodefile',
                    headers={'X-Api-Key': SONARR_API_KEY},
                    params={'seriesId': series_id},
                    timeout=20,
                )
                ef.raise_for_status()
                tracked_paths = [(f.get('relativePath') or '').lower() for f in ef.json()]
            except Exception:
                continue
            if not tracked_paths:
                continue
            # Match torrents against this series, then group by which
            # EPISODE each one is for (parsed straight from the release
            # name via EPISODE_RE) — not by fuzzy-matching against Sonarr's
            # tracked episodefile.relativePath. Sonarr renames imported
            # files to its own naming scheme, which frequently doesn't
            # fuzzy-match the raw release name at all, so grouping by
            # tracked-path match silently drops real duplicates before
            # they're ever compared (confirmed live 2026-07-30: House of
            # the Dragon S03E06 — none of 3 duplicate torrents matched
            # episodefile.relativePath, so the old series-wide check AND an
            # earlier per-tracked-path-grouped attempt both silently no-opped).
            # Excludes in-flight torrents (progress < 99%) — same reasoning
            # as the Radarr pass above: an upgrade still downloading can't be
            # a duplicate of the file already on disk, and history/filename
            # matching can never identify it as the keeper before it imports.
            matched_hashes = [
                h for h, info in sonarr_torrents.items()
                if torrent_matches_any_title(info.get('name', ''), title_variants)
                and (info.get('progress') or 0) >= 99.0
            ]
            if not matched_hashes:
                continue
            # Sonarr's own import history (downloadIds it actually used) — the
            # flat, append-only keeper set. Used by the per-episode pass below,
            # exactly as before.
            imported_ids = _sonarr_series_imported_download_ids(series_id)
            latest_keeper_map = _sonarr_latest_keeper_by_episode_key(series_id)
            # sourceTitle of the newest import per episode — fallback keeper
            # signal for episodes whose kept import has a blank downloadId
            # (both downloadId methods above drop those rows).
            source_title_map = _sonarr_latest_source_title_by_episode_key(series_id)
            # Season-pack ⇄ singles pass. A season pack has no SxxExx token, so
            # it never joins an episode group below; without this the singles it
            # replaced keep seeding forever. Coverage is decided from Sonarr's
            # import history (keeper_pack_seasons = seasons whose CURRENT keeper
            # is a pack), NOT from a pack torrent being present in Deluge — the
            # real The Agency case had the pack imported and gone from the
            # sonarr-labeled set while the 10 singles kept seeding. A single that
            # is itself the current keeper (repack imported after the pack) is
            # spared. Seasons Sonarr still keeps via singles are left untouched.
            keeper_ids, keeper_pack_seasons = _sonarr_keeper_pack_info(series_id)
            matched_names = {h: sonarr_torrents[h].get('name', '') for h in matched_hashes}
            superseded_by_pack = set(
                select_singles_superseded_by_pack(matched_names, keeper_ids, keeper_pack_seasons)
            )
            for h in superseded_by_pack:
                name = sonarr_torrents[h].get('name', '') or ''
                em = EPISODE_RE.search(name)
                season = int(em.group(0)[1:3]) if em else None
                if _sonarr_import_pending(h):
                    log.info(f'  skip superseding "{sonarr_torrents[h].get("name")}" (grabbed recently, not imported yet -- awaiting import)')
                    continue
                action = 'WOULD relabel' if dry_run else 'relabeling'
                log.info(f'  {action} superseded (season pack covers it): "{name}" (series {series_id}: {series.get("title")}, S{season:02d})')
                report.append({
                    'series_id': series_id,
                    'series': series.get('title'),
                    'season': season,
                    'single_hash': h,
                    'single_name': name,
                })
                if not dry_run:
                    supersede_torrent(h)
                relabeled += 1
            # Inverse case (Make That Movie S01): Sonarr's current keepers for a
            # season are the SINGLES but a season-PACK torrent is still seeding in
            # the sonarr-labeled set — that pack is redundant and would seed
            # forever. Keyed on POSITIVE evidence of single keepers (a season
            # merely absent from keeper_pack_seasons could have nothing imported
            # at all, where the pack might be the only copy), so a pack in any
            # other season is never touched.
            keeper_single_seasons = _sonarr_keeper_single_seasons(series_id)
            superseded_redundant_packs = set(
                select_pack_superseded_by_singles(matched_names, keeper_ids, keeper_single_seasons)
            )
            for h in superseded_redundant_packs:
                name = sonarr_torrents[h].get('name', '') or ''
                sm = SEASON_RE.search(name)
                season = int(sm.group(1)) if sm else None
                if _sonarr_import_pending(h):
                    log.info(f'  skip superseding "{sonarr_torrents[h].get("name")}" (grabbed recently, not imported yet -- awaiting import)')
                    continue
                action = 'WOULD relabel' if dry_run else 'relabeling'
                log.info(f'  {action} superseded (singles are the keepers): "{name}" (series {series_id}: {series.get("title")}, S{season:02d})')
                report.append({
                    'series_id': series_id,
                    'series': series.get('title'),
                    'season': season,
                    'pack_hash': h,
                    'pack_name': name,
                })
                if not dry_run:
                    supersede_torrent(h)
                relabeled += 1
            # Same-season pack-vs-pack pass: two season packs for the SAME
            # series+season both seeding (e.g. an x264 and an HEVC rip of S01)
            # are invisible to every other pass — packs carry no SxxExx token,
            # so they never join a per-episode group, and neither pack-vs-single
            # pass compares packs against each other. Keep the higher-codec
            # pack (tie-break on keeper signals), supersede the loser(s). A lone
            # pack for its season is the only copy and is never touched.
            same_season_losers = set(
                select_same_season_pack_losers(series_id, matched_names, keeper_ids, imported_ids)
            )
            for h in same_season_losers:
                name = sonarr_torrents[h].get('name', '') or ''
                sm = SEASON_RE.search(name)
                season = int(sm.group(1)) if sm else None
                if _sonarr_import_pending(h):
                    log.info(f'  skip superseding "{sonarr_torrents[h].get("name")}" (grabbed recently, not imported yet -- awaiting import)')
                    continue
                action = 'WOULD relabel' if dry_run else 'relabeling'
                log.info(f'  {action} superseded (same-season pack, lower codec): "{name}" (series {series_id}: {series.get("title")}, S{season:02d})')
                report.append({
                    'series_id': series_id,
                    'series': series.get('title'),
                    'season': season,
                    'pack_hash': h,
                    'pack_name': name,
                })
                if not dry_run:
                    supersede_torrent(h)
                relabeled += 1
            # Skip these packs in the per-episode grouping below (they carry no
            # SxxExx token anyway, but keep the skip set explicit).
            superseded_by_pack.update(superseded_redundant_packs)
            superseded_by_pack.update(same_season_losers)
            by_episode = {}
            for h in matched_hashes:
                if h in superseded_by_pack:
                    continue  # already handled by the season-pack pass
                name = sonarr_torrents[h].get('name', '')
                m = EPISODE_RE.search(name)
                if not m:
                    continue  # can't tell which episode this is, leave it alone
                by_episode.setdefault(m.group(0).upper(), []).append(h)
            multi = {ep: hashes for ep, hashes in by_episode.items() if len(hashes) > 1}
            if not multi:
                continue
            # Keeper identification, in order of confidence:
            #  1. Sonarr's own import history (downloadId) — unambiguous,
            #     Sonarr told us exactly which download it actually used.
            #  2. Exact filename match against a tracked episodefile path —
            #     fallback for series where history lookup fails/is thin.
            # If neither identifies exactly one keeper, skip and warn —
            # same safety-first philosophy as before, just per-episode now.
            # (imported_ids already fetched above for the season-pack pass.)
            for ep, hashes in multi.items():
                losers = select_episode_dupe_losers(ep, hashes, latest_keeper_map)
                if losers is not None:
                    keeper = next(h for h in hashes if h not in losers)
                    log.info(f'  {ep} (series {series_id}: {series.get("title")}): keeper via sonarr-latest-history = {keeper[:12]}')
                    for h in losers:
                        if _sonarr_import_pending(h):
                            log.info(f'  skip superseding "{sonarr_torrents[h].get("name")}" (grabbed recently, not imported yet -- awaiting import)')
                            continue
                        action = 'WOULD relabel' if dry_run else 'relabeling'
                        log.info(f'  {action} superseded: "{sonarr_torrents[h].get("name")}" (series {series_id}: {series.get("title")}, {ep})')
                        if not dry_run:
                            supersede_torrent(h)
                        relabeled += 1
                    continue
                keeper = None
                keeper_source = None
                history_keepers = [h for h in hashes if h.lower() in imported_ids]
                if len(history_keepers) == 1:
                    keeper, keeper_source = history_keepers[0], 'sonarr-history'
                else:
                    exact = [h for h in hashes if any(
                        _strip_release_ext(sonarr_torrents[h].get('name', '').lower()) == _strip_release_ext(p)
                        for p in tracked_paths
                    )]
                    if len(exact) == 1:
                        keeper, keeper_source = exact[0], 'filename-exact'
                if keeper is None:
                    # Fallback for episodes whose kept import has a blank
                    # downloadId (both history methods above drop those rows):
                    # match the newest import's sourceTitle against the
                    # candidate release names. Only fires on exactly one match;
                    # otherwise we still skip rather than guess.
                    st_keeper = select_episode_keeper_by_source_title(
                        hashes, matched_names, source_title_map.get(ep)
                    )
                    if st_keeper is not None:
                        keeper, keeper_source = st_keeper, 'sourceTitle'
                if keeper is None:
                    log.warning(f'  skip {ep} (series {series_id}: {series.get("title")}): {len(hashes)} torrents matched, no single keeper identified via history or filename — not relabeling anything')
                    continue
                log.info(f'  {ep} (series {series_id}: {series.get("title")}): keeper via {keeper_source} = {keeper[:12]}')
                for h in hashes:
                    if h == keeper:
                        continue
                    if _sonarr_import_pending(h):
                        log.info(f'  skip superseding "{sonarr_torrents[h].get("name")}" (grabbed recently, not imported yet -- awaiting import)')
                        continue
                    action = 'WOULD relabel' if dry_run else 'relabeling'
                    log.info(f'  {action} superseded: "{sonarr_torrents[h].get("name")}" (series {series_id}: {series.get("title")}, {ep})')
                    if not dry_run:
                        supersede_torrent(h)
                    relabeled += 1
        log.info(f'Sonarr dedup complete{" (DRY RUN)" if dry_run else ""}: {"would relabel" if dry_run else "relabeled"} {relabeled} superseded torrent(s)')
        if relabeled and not dry_run:
            record_activity('dedup', f'Sonarr dedup: relabeled {relabeled} duplicate torrent(s) as superseded')
    except Exception as e:
        log.error(f'Sonarr dedup failed: {e}')
    return report


# ── Unpackerr — remove torrents that had to be extracted ────────────────────
# When unpackerr had to unrar a download so *arr could import, the .rar/.r00
# files stay in the torrent's original folder. Radarr hardlinks the extracted
# .mkv into Media, so the torrent's disk-space cost is pure archive. After
# SEED_DAYS have passed since unpack we remove the torrent + its rar files.
#
# We identify "unpacked" torrents by: the torrent's file list has RAR volumes
# and no main video. Removal also waits until Sonarr or Radarr has imported the
# download (a DownloadFolderImported event for its hash), so a RAR release that
# was never unpacked and imported (Unpackerr down) is kept, not deleted. Library
# seeds skip that wait: their files are kept by the library guard anyway.
# Track state in a sidecar JSON so we know the "unpacked at" timestamp.

_UNPACK_STATE_PATH = os.environ.get('UNPACK_STATE_PATH', '/data/unpacked_torrents.json')


def _arr_imported(torrent_hash):
    """True when Sonarr or Radarr has imported this download, False when every
    configured *arr answered and neither has, None when none is configured or a
    lookup failed. Callers keep the torrent unless this is True."""
    answered, failed = False, False
    for who, url, key in (('Sonarr', SONARR_URL, SONARR_API_KEY), ('Radarr', RADARR_URL, RADARR_API_KEY)):
        if not key:
            continue
        try:
            r = requests.get(f'{url}/api/v3/history', headers={'X-Api-Key': key},
                             params={'downloadId': torrent_hash.upper(), 'eventType': 3, 'pageSize': 10},
                             timeout=15)
            r.raise_for_status()
            records = r.json().get('records') or []
        except Exception as e:
            log.warning(f'[unpack] {who} import check for {torrent_hash[:8]} failed ({type(e).__name__}); keeping it')
            failed = True
            continue
        if any(rec.get('eventType') == 'downloadFolderImported' for rec in records):
            return True
        answered = True
    return None if failed or not answered else False

def _load_unpack_state():
    try:
        with open(_UNPACK_STATE_PATH) as f:
            return _json.load(f)
    except (FileNotFoundError, ValueError):
        return {}

def _save_unpack_state(state):
    try:
        with open(_UNPACK_STATE_PATH, 'w') as f:
            _json.dump(state, f)
    except Exception as e:
        log.warning(f'[unpack] failed to persist state: {e}')

def _torrent_has_rar(files):
    """A RAR release: the torrent's own file list (Deluge-relative paths) has
    RAR volumes and no playable main video. Uses the file list, not the disk,
    so it works for every save_path (library seeds included) whatever the
    container mounts. A torrent with a real .mkv/.mp4 plus a subs .rar is a
    plain-video release, not a RAR one."""
    rels = [f.get('path') or '' for f in files or [] if isinstance(f, dict)]
    if not rar_extract.has_rar_volumes(rels):
        return False
    return not any(episode_retention.is_main_video(r) for r in rels)

def cleanup_unpacked_torrents():
    log.info('Running unpacked-torrent removal pass...')
    try:
        deluge_login()
        torrents = get_all_torrents(['name', 'label', 'save_path', 'files'])
        state = _load_unpack_state()
        now = time.time()
        removed = 0
        # First: mark newly discovered rar-torrents (any save_path, library
        # seeds and movies included; the library guard in remove_torrent
        # keeps their files and queues the RAR sets for unpack-or-delete)
        for h, info in torrents.items():
            if h in state:
                continue
            if info.get('label') == SUPERSEDED_LABEL:
                continue
            if _torrent_has_rar(info.get('files')):
                state[h] = {'first_seen_rar_at': now, 'name': info.get('name', '')}
                log.info(f'[unpack] marking rar-torrent (aging out in {SEED_DAYS}d): {info.get("name")}')
        # Then: remove those that have aged out
        threshold = SEED_DAYS * 86400
        for h in list(state.keys()):
            if h not in torrents:
                # torrent no longer in Deluge, drop from state
                state.pop(h, None)
                continue
            age = now - state[h].get('first_seen_rar_at', now)
            if age >= threshold:
                if not is_library_path(torrents[h].get('save_path')) and _arr_imported(h) is not True:
                    if not state[h].get('import_wait'):
                        state[h]['import_wait'] = now
                        log.info(f'[unpack] keeping rar-torrent aged {age/86400:.1f}d: no Sonarr/Radarr import yet: {state[h].get("name")}')
                        record_activity('cleanup', f'Kept rar-torrent "{state[h].get("name")}": past the {SEED_DAYS}-day window but Sonarr/Radarr never imported it (is Unpackerr running?)')
                    continue
                log.info(f'[unpack] removing rar-torrent aged {age/86400:.1f}d: {state[h].get("name")}')
                r = remove_torrent(h)
                if r == DEFERRED:
                    continue
                record_activity('cleanup', f'Removed rar-torrent "{state[h].get("name")}" (aged {age/86400:.1f}d past the {SEED_DAYS}-day window)')
                state.pop(h, None)
                removed += 1
        _save_unpack_state(state)
        log.info(f'Unpacked-torrent cleanup complete: removed {removed}')
        if removed:
            record_activity('cleanup', f'Removed {removed} unpacked RAR torrent(s) past the 21-day window')
    except Exception as e:
        log.error(f'Unpacked-torrent cleanup failed: {e}')


class UpgradeStateUnreadable(Exception):
    """The upgrade state file exists but can't be read as a JSON object (after a short retry). Nothing may write
    over it: the caller fails closed (no search, no count, no drop decision)."""


UPGRADE_STATE_READ_TRIES = 5
UPGRADE_STATE_READ_DELAY = 0.2


_USENET_STATE_MAPS = ('usenet_counted', 'usenet_counted_src', 'usenet_lane', 'usenet_pending_drop', 'usenet_deciding')


def _usenet_state_shape_ok(st):
    """The Usenet maps of a loaded state are objects (or absent/null); pending-drop and deciding entries are
    objects."""
    for key in _USENET_STATE_MAPS:
        v = st.get(key)
        if v is not None and not isinstance(v, dict):
            return False
    return all(isinstance(e, dict) for key in ('usenet_pending_drop', 'usenet_deciding')
               for e in (st.get(key) or {}).values())


def _load_upgrade_state():
    """The upgrade state dict. A missing file is an empty state. A file that exists but doesn't parse as a JSON
    object (an outside writer mid-write, a disk error) is read again for about a second, then raises
    UpgradeStateUnreadable: an empty dict here would be saved back over the real quota, lane and cursors. The
    Usenet maps (_USENET_STATE_MAPS) must be objects (or absent/null), and the pending-drop and deciding entries
    objects too; any other shape is unreadable the same way (fail closed, never a crash in a reader)."""
    err = None
    for attempt in range(UPGRADE_STATE_READ_TRIES):
        try:
            with open(UPGRADE_STATE_PATH) as f:
                st = _json.load(f)
            if isinstance(st, dict):
                if _usenet_state_shape_ok(st):
                    return st
                err = 'unexpected structure'
            else:
                err = 'not a JSON object'
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            err = type(e).__name__
        if attempt + 1 < UPGRADE_STATE_READ_TRIES:
            time.sleep(UPGRADE_STATE_READ_DELAY)
    log.error(f'[upgrade-batches] upgrade state unreadable ({err}); not using or overwriting it')
    raise UpgradeStateUnreadable(err)

def _load_seed_state():
    try:
        with open(SEED_STATE_PATH) as f:
            return _json.load(f)
    except (FileNotFoundError, ValueError):
        return {}

def _save_upgrade_state(state):
    """Write the whole state atomically: a temp file in the same folder, then os.replace. A reader (the
    scheduler, the gate, an ops job) sees the old file or the new one, never a truncated one. The file keeps
    its mode (and its owner, where allowed); a new file gets the usual mode minus the umask. True when saved,
    False when the write failed (logged with the error type only)."""
    path = UPGRADE_STATE_PATH
    tmp = None
    try:
        try:
            old = os.stat(path)
        except FileNotFoundError:
            old = None
        tmp = os.path.join(os.path.dirname(os.path.abspath(path)),
                           f'.{os.path.basename(path)}.{os.getpid()}.{os.urandom(4).hex()}.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        with os.fdopen(fd, 'w') as f:
            _json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        if old is not None:
            os.chmod(tmp, stat.S_IMODE(old.st_mode))
            try:
                os.chown(tmp, old.st_uid, old.st_gid)
            except OSError:
                pass        # not allowed (not root): the file is ours anyway
        os.replace(tmp, path)
        tmp = None
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f'[upgrade-batches] failed to persist state: {type(e).__name__}')
        return False
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


# Lock order: _upgrade_gate_lock, then _upgrade_state_lock, never the reverse. The state lock guards one
# read-modify-write of the state file and is never held across HTTP. The gate lock (defined with the lane code)
# is held across a whole lane decision, lane read included.
_upgrade_state_lock = threading.RLock()


def _update_upgrade_state_checked(mutate):
    """The one way to write the upgrade state file: under the lock, re-read it from disk, let `mutate(state)`
    change only what the caller owns, save, and return (state, saved). A caller that read the file earlier (a
    bulk search waits minutes in between) never writes its stale copy back over another writer's keys. Raises
    UpgradeStateUnreadable (nothing written) when the file can't be read. Never hold anything slow (HTTP,
    SABnzbd, Deluge) inside `mutate`."""
    with _upgrade_state_lock:
        state = _load_upgrade_state()
        mutate(state)
        saved = _save_upgrade_state(state) is not False
        return state, saved


def _update_upgrade_state(mutate):
    """_update_upgrade_state_checked for callers that only need the state (a failed save is logged there)."""
    return _update_upgrade_state_checked(mutate)[0]

def weekly_quota_state(state, now=None):
    """Shared radarr+sonarr upgrade quota for the rolling 7-day window.

    Reads the top-level 'quota' entry ({'count': int, 'week_start': ISO-8601})
    from the upgrade state dict. When the key is absent, or week_start is
    unparseable, or at least 7 days have elapsed since it, the window has
    expired (also when 'count' is not an int) and a FRESH {'count': 0, 'week_start': <now>} entry is returned as
    a new dict -- the passed-in state is never mutated. Otherwise the existing
    entry is returned unchanged. `now` defaults to a naive-UTC clock (same
    convention as upgrade_batch_due). Callers check remaining capacity via
    WEEKLY_UPGRADE_QUOTA - entry['count'] before running a pass."""
    if now is None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
    fresh = {'count': 0, 'week_start': now.isoformat()}
    entry = (state or {}).get('quota')
    if not isinstance(entry, dict):
        return fresh
    count = entry.get('count')
    if not isinstance(count, int) or isinstance(count, bool):
        return fresh  # a count that is not a number (outside edit): window expired, so the poll is never wedged
    try:
        week_start = datetime.fromisoformat(entry.get('week_start'))
    except (TypeError, ValueError):
        return fresh  # unparseable stamp -> window expired, never wedge
    if (now - week_start).total_seconds() >= 7 * 86400:
        return fresh
    return entry

def record_upgrades_found(state, n):
    """Record n upgrades confirmed queued against the shared weekly quota.

    Takes the current quota entry (resetting to a fresh window first if it has
    expired), adds n to its 'count', writes it back into state['quota'] and
    persists via _save_upgrade_state. Does NOT enforce the cap itself --
    callers check WEEKLY_UPGRADE_QUOTA - entry['count'] before deciding
    whether to run a pass."""
    def add(st):
        entry = weekly_quota_state(st)
        st['quota'] = {'count': entry.get('count', 0) + n, 'week_start': entry['week_start']}
    state.update(_update_upgrade_state(add))

def _save_seed_state(state):
    try:
        with open(SEED_STATE_PATH, 'w') as f:
            _json.dump(state, f)
    except Exception as e:
        log.warning(f'[seed-tracking] failed to persist state: {e}')

def cleanup_stalled_seeds(dry_run=False):
    """Weekly review of every labeled torrent currently seeding (unlabeled/
    unmanaged torrents are skipped -- this app doesn't know what they are).
    This explicitly includes LIBRARY_SEED_LABEL: those are the intended
    target -- old library-seed torrents sitting quiet for months where the
    seeded file IS the live Plex media. If a torrent has seeded at least
    STALL_SEED_MIN_DAYS and uploaded less than STALL_UPLOAD_THRESHOLD_BYTES
    since the last weekly check, AND the swarm already has more than
    STALL_MIN_SWARM_SEEDS other seeds (tracker's total_seeds), it's dead
    weight -- unseed it. First time a torrent is seen it only gets a
    baseline recorded (no prior week to compare against, so no removal). If
    total_seeds is unavailable (tracker hasn't scraped yet, reported as
    -1/missing), the swarm size is unknown and the torrent is NOT removed —
    missing data means "don't know", never "safe to remove".

    Files are deleted only when every file is verifiably imported (hardlinked,
    nlink > 1) and none sits under the media tree -- the library keeps its own
    link, so only the duplicate download copy goes. Anything else (library-seed
    torrents, where the file IS the live media; unreadable or un-imported
    files) is only unseeded and the file(s) on disk are left untouched.

    dry_run=True reports what WOULD be removed without removing anything
    and without touching the persisted state file (so a preview run
    doesn't consume/reset the real week-over-week baseline). Returns a
    list of candidate dicts for the caller (e.g. the preview endpoint)."""
    log.info(f'Running weekly stalled-seed review{" (DRY RUN)" if dry_run else ""}...')
    candidates = []
    try:
        deluge_login()
        torrents = get_all_torrents()
        state = _load_seed_state()
        removed = 0
        earners = deluge_trim.top_earners(torrents, SEED_KEEP_TOP_EARNERS)
        for h, info in torrents.items():
            if not (info.get('label') or '').strip():
                continue  # unlabeled/unmanaged torrent -- not ours to touch
            if (info.get('label') or '') in (GLACIER_HOLD_LABEL, WATCH_HOLD_LABEL):
                continue  # waiting on disk1 or a viewer; the hold pass puts it back
            if info.get('state') in ('Queued', 'Downloading', 'Checking', 'Allocating'):
                continue
            uploaded = info.get('total_uploaded', 0)
            prev = state.get(h)
            if not dry_run:
                state[h] = {'total_uploaded': uploaded}
            if prev is None:
                continue
            if h in earners:
                continue  # top earner: keeps seeding (the owner, 11-21)
            if info.get('seeding_time', 0) < STALL_SEED_MIN_DAYS * 86400:
                continue
            gained = uploaded - prev.get('total_uploaded', 0)
            if gained >= STALL_UPLOAD_THRESHOLD_BYTES:
                continue
            swarm_seeds = info.get('total_seeds')
            # libtorrent reports -1 (or the key may be absent) when the
            # tracker hasn't scraped yet -- unknown, not zero. Fail safe.
            if swarm_seeds is None or swarm_seeds < 0 or swarm_seeds <= STALL_MIN_SWARM_SEEDS:
                log.info(f'[seed-tracking] skipping stalled candidate (swarm seeds unknown/low, '
                         f'safety gate): {info.get("name")} (total_seeds={swarm_seeds})')
                continue
            action = 'WOULD unseed' if dry_run else 'unseeding'
            log.info(f'[seed-tracking] {action} stalled seed: {info.get("name")} '
                     f'(+{gained/1e6:.1f}MB uploaded since last week\'s check, '
                     f'{swarm_seeds} other swarm seeds)')
            candidates.append({
                'hash': h,
                'name': info.get('name'),
                'label': info.get('label'),
                'seeding_days': round(info.get('seeding_time', 0) / 86400, 1),
                'uploaded_since_last_check_mb': round(gained / 1e6, 1),
                'swarm_seeds': swarm_seeds,
            })
            if not dry_run:
                # Delete the files only when every video is verifiably in the library (hardlinked or copy-imported)
                # and none sits under the media tree; otherwise unseed and keep them.
                files = (_deluge_rpc('core.get_torrent_status', [h, ['files']]) or {}).get('files')
                drop = episode_retention.remove_data_for(dict(info, files=files, hash=h), _library_has_file)
                r = remove_torrent(h, remove_data=drop)
                if r == DEFERRED:
                    continue
                state.pop(h, None)
            removed += 1
        if not dry_run:
            for h in list(state.keys()):
                if h not in torrents:
                    state.pop(h, None)
            _save_seed_state(state)
        log.info(f'Stalled-seed review complete{" (DRY RUN)" if dry_run else ""}: '
                 f'{"would remove" if dry_run else "removed"} {removed}')
        if removed and not dry_run:
            record_activity('cleanup', f'Unseeded {removed} stalled torrent(s), imported download copies deleted (≥{STALL_SEED_MIN_DAYS}d seeded, negligible upload since last week, >{STALL_MIN_SWARM_SEEDS} other swarm seeds)')
    except Exception as e:
        log.error(f'Stalled-seed review failed: {e}')
    return candidates

def queue_dupe_cleanup_scheduler():
    """Once a week, remove duplicate Radarr/Sonarr downloads of the same
    movie or episodes, keeping the best one (ties broken by keeping whichever
    was queued first). Added 2026-08-22 after investigating repeated re-grabs
    from monthly_upgrade_cycle's bulk upgrade searches -- those are expected
    (the search is designed to keep chasing better releases over time), but
    the brief multi-entry window they create in the queue was only ever
    cleaned up on-demand by cleanup_radarr_queue_dupes(), never on a
    schedule of its own."""
    while True:
        time.sleep(7 * 24 * 3600)  # weekly
        cleanup_radarr_queue_dupes()
        cleanup_sonarr_queue_dupes()


def stalled_seed_scheduler():
    if not STALL_AUTOMATION_ENABLED:
        log.info('Stalled-seed automation disabled (STALL_AUTOMATION_ENABLED=false) — '
                 'use GET /run-stalled-seeds to preview, or set the env var to enable weekly auto-removal')
        return
    while True:
        time.sleep(STALL_CHECK_INTERVAL)
        cleanup_stalled_seeds()


# Both queue-dupe passes below run from three places now: the daily
# cleanup_scheduler, the weekly queue_dupe_cleanup_scheduler, and -- new --
# dedupe_grabbed_release() on the Grab webhook's own thread. Two Grab
# webhooks for the same movie land seconds apart (that is the whole reason
# this feature exists), so two passes can otherwise interleave: each reads
# the candidate set before the other writes, and if their progress readings
# straddle a score tie they can pick DIFFERENT keepers and remove both
# copies. Serializing the passes makes each one read a settled world. A
# grab-time caller blocking behind a scheduled sweep costs nothing -- it is
# already a detached daemon thread and the webhook has been answered.
_queue_dupe_lock = threading.RLock()


def _serialized(fn):
    """Run fn under _queue_dupe_lock. Reentrant, so a pass may call another."""
    def wrapper(*args, **kwargs):
        with _queue_dupe_lock:
            return fn(*args, **kwargs)
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


def _radarr_grab_identity(download_id, strict=False):
    """(movieId, customFormatScore) for a torrent hash, from Radarr's grab
    history. Returns (None, 0) when Radarr has no grab on record.

    Needed because a throttled torrent is NOT in Radarr's queue (see the
    blind-spot note on cleanup_radarr_queue_dupes), so its movieId has to
    come from history instead of from a queue record."""
    if not (RADARR_API_KEY and download_id):
        return None, 0
    try:
        r = requests.get(
            f'{RADARR_URL}/api/v3/history',
            headers={'X-Api-Key': RADARR_API_KEY},
            params={'downloadId': download_id.upper(), 'pageSize': 50},
            timeout=15,
        )
        r.raise_for_status()
        records = r.json().get('records') or []
    except Exception as e:
        log.warning(f'Radarr queue dedupe: history lookup for {download_id[:8]} failed: {e}')
        if strict:
            raise
        return None, 0
    grabs = [rec for rec in records if rec.get('eventType') == 'grabbed']
    if not grabs:
        return None, 0
    grabs.sort(key=lambda rec: rec.get('date') or '')
    latest = grabs[-1]
    try:
        score = int((latest.get('data') or {}).get('customFormatScore') or 0)
    except (TypeError, ValueError):
        score = 0
    return latest.get('movieId'), score


def reorder_deluge_queue(torrents, first=None):
    """Policy P1 (strict lanes): normal sonarr/radarr torrents above recent
    upgrades (*_UPG_PRIORITY_LABEL) above old upgrades (*_UPG_LABEL).

    `torrents` is hash -> info for UNFINISHED torrents only (progress < 100);
    finished ones are ignored defensively. One queue_bottom per upgrade lane
    (recent first, then old, so old ends up lowest), then one queue_top for the
    normals, which lands them above both lanes. `first` (optional hash) is
    placed at the head of its own lane, never across lanes. Only queue
    positions change -- never speed limits. Best-effort: never raises."""
    try:
        normal_labels = {'sonarr', 'radarr'}
        recent_labels = {SONARR_UPG_PRIORITY_LABEL, RADARR_UPG_PRIORITY_LABEL}
        old_labels = {SONARR_UPG_LABEL, RADARR_UPG_LABEL}
        lanes = {'normal': [], 'recent': [], 'old': []}
        for h, i in (torrents or {}).items():
            if (i.get('progress') or 0) >= 100:
                continue
            label = i.get('label', '') or ''
            if label in normal_labels:
                lanes['normal'].append(h)
            elif label in recent_labels:
                lanes['recent'].append(h)
            elif label in old_labels:
                lanes['old'].append(h)
        # Deluge sorts the ids of a queue_top/queue_bottom call by their current
        # queue position, so the order passed in is ignored. To lead a lane with
        # `first`, move it alone first and the rest of the lane after it.
        def _move(method, hashes, rid):
            session.post(
                f'{DELUGE_URL}/json',
                json={'method': method, 'params': [hashes], 'id': rid},
                timeout=10,
            ).raise_for_status()

        for key, rid in (('recent', 21), ('old', 22)):
            hs = lanes[key]
            if not hs:
                continue
            if first in hs:
                _move('core.queue_bottom', [first], rid)
                rest = [h for h in hs if h != first]
                if rest:
                    _move('core.queue_bottom', rest, rid)
            else:
                _move('core.queue_bottom', hs, rid)
        hs = lanes['normal']
        if hs:
            if first in hs:
                rest = [h for h in hs if h != first]
                if rest:
                    _move('core.queue_top', rest, 23)
                _move('core.queue_top', [first], 23)
            else:
                _move('core.queue_top', hs, 23)
        log.info(f"Queue lanes: {len(lanes['normal'])} normal > {len(lanes['recent'])} recent upgrades > "
                 f"{len(lanes['old'])} old upgrades")
    except Exception as e:
        log.warning(f'Queue lane reorder failed: {e}')


def _promote_keeper(torrent_hash, torrents):
    """After a duplicate pass drops losers, move the surviving keeper to the
    top of its upgrade lane (never above normal grabs) if it is still
    incomplete. A throttled-lane keeper
    sits at the BOTTOM of the queue (handle_grab queue_bottom), so while its
    lower-scoring duplicates held the active-download slots it stayed Queued
    at 0% -- Spider-Man: Brand New Day's DUDU keeper waited 36h while the
    superseded-but-still-downloading AMZN/NORDiC losers ran, and none of
    them ever imported. Best-effort: never raises."""
    try:
        info = torrents.get(torrent_hash) or {}
        if not torrent_hash or not info or (info.get('progress') or 0) >= 99.0:
            return
        # Throttled older-year upgrades must stay at the bottom of their lane.
        lbl = info.get('label')
        if lbl in (RADARR_UPG_LABEL, SONARR_UPG_LABEL):
            log.info(f'skip promote, older-year upgrade lane: {torrent_hash[:8]} label={lbl}')
            return
        # The keeper is an upgrade: lead its own lane, never jump normal grabs.
        unfinished = {h: i for h, i in torrents.items() if (i.get('progress') or 0) < 100}
        reorder_deluge_queue(unfinished, first=torrent_hash)
        log.info(f'Duplicate pass: moved surviving keeper {torrent_hash[:8]} to top of its upgrade lane')
    except Exception as e:
        log.warning(f'Duplicate pass: could not promote keeper {torrent_hash[:8]}: {e}')


def _dupe_candidate_sort_key(c):
    """Keep the highest custom-format score. On a tie prefer whichever has
    actually pulled bytes (throwing away a part-finished download wastes the
    bandwidth already spent), then whichever was grabbed first -- queue ids
    are Radarr's auto-incrementing primary keys, and torrents with no queue
    record at all sort last."""
    return (-codec_rank(c['title']), -c['score'], -c['progress'], c['order'])


@_serialized
def cleanup_radarr_queue_dupes(movie_id=None, dry_run=False):
    """Remove duplicate downloads of the same movie, keeping the highest
    scoring one.

    Pass movie_id to restrict the comparison to a single film. That is the
    grab-time entry point (see dedupe_grabbed_release): a duplicate then
    lives for seconds instead of up to a day, and the second copy is
    dropped before it has pulled anything. Scoping narrows what is
    COMPARED, not what is read -- a lane torrent's movieId is only
    knowable from its grab history, so the candidate set is still gathered
    the same way; nothing outside the named movie's group is touched.
    Returns the number of entries removed.

    Radarr's own /api/v3/queue is NOT a complete view of what Radarr has
    grabbed, and that blind spot is what let the duplicate grabs pile up:
    Radarr's Deluge client only reports torrents carrying its configured
    category label (Deluge.GetItems -> GetTorrentsByLabel(MovieCategory)),
    so the moment this service relabels a throttled upgrade from 'radarr' to
    RADARR_UPG_LABEL -- which handle_grab does within seconds of the Grab
    webhook -- the torrent drops out of the download-client item list and
    its queue record disappears. Every throttled upgrade is therefore
    invisible here, so grouping queue records alone always found one entry
    per movie and removed nothing, exactly for the population this pass
    exists to police. (Same blind spot defeats Radarr's own
    QueueSpecification, which is why a second release for the same movie
    gets grabbed in the first place.)

    So the candidate set is the queue PLUS the in-flight torrents sitting in
    the throttled lane, whose movieId comes from Radarr's grab history.
    Losers that still have a queue record are removed through the queue API
    as before; losers that don't are relabeled SUPERSEDED_LABEL, handing
    them to the existing cleanup_superseded / queued_superseded_targets
    path rather than deleting data from under the tracker."""
    scope = f' (movie {movie_id})' if movie_id is not None else ''
    log.info(f'Running Radarr queue duplicate cleanup{scope}...')
    if not RADARR_API_KEY:
        log.info('  no RADARR_API_KEY, skip')
        return 0
    try:
        r = requests.get(
            f'{RADARR_URL}/api/v3/queue',
            headers={'X-Api-Key': RADARR_API_KEY},
            params={'pageSize': 500, 'includeUnknownMovieItems': False},
            timeout=15
        )
        r.raise_for_status()
        records = r.json().get('records', [])
    except Exception as e:
        log.error(f'Radarr queue cleanup failed: {e}')
        return 0

    # Group queue items by movieId
    by_movie = {}
    queue_hashes = set()
    for item in records:
        item_movie_id = item.get('movieId')
        if not item_movie_id:
            continue
        dl = (item.get('downloadId') or '').lower()
        if dl:
            queue_hashes.add(dl)
        size = item.get('size') or 0
        sizeleft = item.get('sizeleft')
        if sizeleft is None:
            sizeleft = size
        progress = (1 - (sizeleft / size)) * 100 if size else 0
        by_movie.setdefault(item_movie_id, []).append({
            'source': 'queue',
            'queue_id': item.get('id'),
            'hash': dl,
            'title': item.get('title'),
            'score': item.get('customFormatScore') or 0,
            'progress': progress,
            'order': item.get('id') or 0,
        })

    # Fold in the throttled lane, which the queue can't see.
    try:
        deluge_login()
        torrents = get_all_torrents(force=True)
        deluge_ok = True
    except Exception as e:
        log.warning(f'Radarr queue dedupe: Deluge unreachable, queue-only pass: {e}')
        torrents = {}
        deluge_ok = False
    for h, info in torrents.items():
        if info.get('label') != RADARR_UPG_LABEL:
            continue
        if h.lower() in queue_hashes:
            continue
        # Only in-flight downloads compete for bandwidth. A finished one is
        # the import path's business, and relabeling something that's
        # seeding would risk a hit-and-run.
        progress = info.get('progress') or 0
        if progress >= 99.0:
            continue
        lane_movie_id, score = _radarr_grab_identity(h)
        if not lane_movie_id:
            continue
        by_movie.setdefault(lane_movie_id, []).append({
            'source': 'throttled',
            'queue_id': None,
            'hash': h.lower(),
            'title': info.get('name'),
            'score': score,
            'progress': progress,
            'order': float('inf'),
        })

    if movie_id is not None:
        by_movie = {k: v for k, v in by_movie.items() if k == movie_id}

    removed = 0
    report_list = []
    for group_movie_id, items in by_movie.items():
        if len(items) <= 1:
            continue
        items.sort(key=_dupe_candidate_sort_key)
        best = items[0]
        log.info(f'Radarr queue: movie {group_movie_id} has {len(items)} entries, keeping "{best["title"]}" (score: {best["score"]})')
        for item in items[1:]:
            # Per-item try/except: one failed removal (a queue record that
            # vanished between fetch and delete, a Deluge hiccup) must not
            # abort the whole pass and leave every later movie duplicated.
            try:
                # A "queue" record can still be sitting there long after its
                # torrent finished downloading and started seeding -- Radarr
                # only drops a queue entry on successful IMPORT, so a stuck
                # import (Godzilla 2014, HnR 2026-09-22: repeated failed
                # imports over 5 days while the torrent quietly seeded)
                # leaves it visible here indefinitely. removeFromClient=True
                # tells Radarr to delete straight from Deluge through its OWN
                # download-client integration -- that never goes through
                # remove_torrent()'s HnR guard at all. So: only hard-delete
                # via the client when Deluge doesn't already know about this
                # download (nothing seeding, nothing to protect); once it's
                # a real Deluge torrent, drop the queue record without
                # touching the client and hand it to supersede_torrent
                # instead, same as the throttled-lane case below -- which
                # feeds the SEED_DAYS-gated cleanup_superseded path rather
                # than deleting out from under the tracker.
                already_in_deluge = bool(item['hash']) and item['hash'] in torrents
                if dry_run:
                    if item['source'] != 'queue':
                        log.info(f'[dry-run] Radarr queue: would supersede throttled duplicate "{item["title"]}" (score: {item["score"]})')
                    elif already_in_deluge:
                        log.info(f'[dry-run] Radarr queue: would drop stuck queue record and supersede already-downloaded duplicate "{item["title"]}" (score: {item["score"]})')
                    else:
                        log.info(f'[dry-run] Radarr queue: would remove duplicate "{item["title"]}" (score: {item["score"]})')
                    removed += 1
                elif not deluge_ok and item['source'] == 'queue':
                    log.warning(f'Radarr queue: seeding state unknown, deferring "{item["title"]}" (score: {item["score"]})')
                    continue
                elif item['source'] == 'queue' and already_in_deluge:
                    # Only drop queue record and supersede if the keeper was actually imported.
                    if _keeper_import_confirmed(RADARR_URL, RADARR_API_KEY, best['hash']):
                        log.info(f'Radarr queue: dropping stuck queue record for already-downloaded duplicate "{item["title"]}" (score: {item["score"]}) \u2014 superseding torrent instead of removing from client')
                        del_r = requests.delete(
                            f'{RADARR_URL}/api/v3/queue/{item["queue_id"]}',
                            headers={'X-Api-Key': RADARR_API_KEY},
                            params={'removeFromClient': False, 'blocklist': False},
                            timeout=15
                        )
                        del_r.raise_for_status()
                        supersede_torrent(item['hash'])
                        removed += 1
                    else:
                        log.warning(f'dedupe: keeper not imported, deferring (movie {group_movie_id}: {best["hash"][:12]})')
                elif item['source'] == 'queue':
                    log.info(f'Radarr queue: removing duplicate "{item["title"]}" (score: {item["score"]})')
                    del_r = requests.delete(
                        f'{RADARR_URL}/api/v3/queue/{item["queue_id"]}',
                        headers={'X-Api-Key': RADARR_API_KEY},
                        params={'removeFromClient': True, 'blocklist': False},
                        timeout=15
                    )
                    del_r.raise_for_status()
                    log_removal('cleanup_radarr_queue_dupes', item['hash'], item['title'],
                                'duplicate queue record removed from client',
                                {'radarr_movie_id': group_movie_id, 'queue_id': item['queue_id'], 'score': item['score']})
                    removed += 1
                else:
                    # Only supersede if the keeper was actually imported.
                    if _keeper_import_confirmed(RADARR_URL, RADARR_API_KEY, best['hash']):
                        log.info(f'Radarr queue: superseding throttled duplicate "{item["title"]}" (score: {item["score"]})')
                        supersede_torrent(item['hash'])
                        removed += 1
                    else:
                        log.warning(f'dedupe: keeper not imported, deferring (movie {group_movie_id}: {best["hash"][:12]})')
            except Exception as e:
                log.warning(f'Radarr queue dedupe: could not drop "{item["title"]}": {e}')
        if not dry_run:
            _promote_keeper(best['hash'], torrents)
        if dry_run:
            report_list.append({
                'movie_id': group_movie_id,
                'keep': {'title': best['title'], 'score': best['score'], 'source': best['source']},
                'would_drop': [
                    {'title': item['title'], 'score': item['score'], 'source': item['source'], 'hash': item.get('hash')}
                    for item in items[1:]
                ],
            })
    log.info(f'Radarr queue cleanup complete{scope}{" (DRY RUN)" if dry_run else ""}: '
             f'{"would remove" if dry_run else "removed"} {removed} duplicate entries')
    if removed and not dry_run:
        record_activity('dedup', f'Radarr queue: removed {removed} duplicate queue entr(y/ies)')
    return report_list if dry_run else removed


def _sonarr_grab_identity(download_id, strict=False):
    """(seriesId, frozenset(episodeIds), customFormatScore) for a torrent
    hash, from Sonarr's grab history. Returns (None, frozenset(), 0) when
    Sonarr has no grab on record.

    Needed because a throttled torrent is NOT in Sonarr's queue (see the
    blind-spot note on cleanup_sonarr_queue_dupes), so its identity has to
    come from history instead of from a queue record.

    Sonarr's history is per-episode: one 'grabbed' record is written for
    EVERY episode a release covers, all sharing the one downloadId. So a
    season pack's identity is the union of those records' episodeIds --
    that union is exactly the set of episodes this torrent will deliver,
    which is what makes two grabs duplicates of each other."""
    if not (SONARR_API_KEY and download_id):
        return None, frozenset(), 0
    try:
        r = requests.get(
            f'{SONARR_URL}/api/v3/history',
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'downloadId': download_id.upper(), 'pageSize': 200},
            timeout=15,
        )
        r.raise_for_status()
        records = r.json().get('records') or []
    except Exception as e:
        log.warning(f'Sonarr queue dedupe: history lookup for {download_id[:8]} failed: {e}')
        if strict:
            raise
        return None, frozenset(), 0
    grabs = [rec for rec in records if rec.get('eventType') == 'grabbed']
    if not grabs:
        return None, frozenset(), 0
    grabs.sort(key=lambda rec: rec.get('date') or '')
    episodes = {rec.get('episodeId') for rec in grabs if rec.get('episodeId')}
    latest = grabs[-1]
    try:
        score = int((latest.get('data') or {}).get('customFormatScore') or 0)
    except (TypeError, ValueError):
        score = 0
    return latest.get('seriesId'), frozenset(episodes), score


def _sonarr_dupe_candidate_sort_key(c):
    """Keeper preference within one series, best first.

    COVERAGE comes before score, which is the one real departure from the
    Radarr key. A movie grab is all-or-nothing, but a TV grab covers a set
    of episodes, and dropping a 10-episode season pack because one
    single-episode grab inside it scores higher would leave nine episodes
    with nothing in flight and force a fresh search. Keeping the pack only
    costs a later per-episode upgrade, which Sonarr does on its own. After
    that it is the Radarr key: highest custom-format score, then whichever
    has actually pulled bytes (throwing away a part-finished download
    wastes the bandwidth already spent), then whichever was grabbed first
    -- queue ids are Sonarr's auto-incrementing primary keys, and torrents
    with no queue record at all sort last."""
    return (-len(c['episodes']), -codec_rank(c['title']), -c['score'], -c['progress'], c['order'])


@_serialized
def cleanup_sonarr_queue_dupes(series_id=None, dry_run=False):
    """Remove duplicate downloads of the same episodes, keeping the best
    covering release.

    Pass series_id to restrict the comparison to a single series. That is
    the grab-time entry point (see dedupe_grabbed_release). Note the scope
    is the SERIES, not the episode set: whether the release just grabbed is
    redundant can only be decided against every other in-flight release of
    that series -- a season pack already downloading may cover it. Inside
    the group the identity and subset rules below are unchanged, which is
    what keeps grab-time dedupe from doing what naive seriesId grouping
    does (delete a legitimate second episode). Scoping narrows what is
    COMPARED, not what is read. Returns the number of downloads removed.

    Sonarr's /api/v3/queue is NOT a complete view of what Sonarr has
    grabbed, and that blind spot is what lets duplicate grabs pile up:
    Sonarr's Deluge client only reports torrents carrying its configured
    category label (Deluge.GetItems -> GetTorrentsByLabel(TvCategory)), so
    the moment this service relabels a throttled upgrade from 'sonarr' to
    SONARR_UPG_LABEL -- which handle_grab does within seconds of the Grab
    webhook -- the torrent drops out of the download-client item list and
    its queue record disappears. Every throttled upgrade is therefore
    invisible here. (Same blind spot defeats Sonarr's own
    QueueSpecification, which is why a second release for the same episode
    gets grabbed in the first place.) This is the Sonarr counterpart of
    cleanup_radarr_queue_dupes, which had no Sonarr equivalent at all.

    Identity is where the two services genuinely differ. A movie is one
    movieId; a TV grab is a SET of episodes -- one episode, a multi-episode
    file, or a whole season pack -- so seriesId alone is not an identity at
    all (two different episodes of one series are not duplicates). Two
    grabs are duplicates only where their episode sets actually overlap,
    and a candidate is only dropped when its episode set is a SUBSET of a
    keeper's, i.e. the keeper delivers everything the loser would. Packs
    that merely straddle each other (S01E01-05 vs S01E04-10) are both
    kept: neither is redundant and dropping either loses episodes. So is a
    candidate covered only by the union of two separate keepers -- its
    episodes would then depend on two downloads both succeeding.

    Sonarr also writes one queue record PER EPISODE, so a season pack is N
    records sharing a downloadId; those are folded back into one candidate
    before anything is compared, and removed together through the queue
    bulk endpoint.

    Losers that still have a queue record are removed through the queue
    API; losers that don't are relabeled SUPERSEDED_LABEL, handing them to
    the existing cleanup_superseded / queued_superseded_targets path
    rather than deleting data from under the tracker."""
    scope = f' (series {series_id})' if series_id is not None else ''
    log.info(f'Running Sonarr queue duplicate cleanup{scope}...')
    if not SONARR_API_KEY:
        log.info('  no SONARR_API_KEY, skip')
        return 0
    try:
        r = requests.get(
            f'{SONARR_URL}/api/v3/queue',
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'pageSize': 1000, 'includeUnknownSeriesItems': False},
            timeout=15
        )
        r.raise_for_status()
        records = r.json().get('records', [])
    except Exception as e:
        log.error(f'Sonarr queue cleanup failed: {e}')
        return 0

    # Fold the per-episode queue records back into one candidate per
    # download. Keyed by downloadId where there is one; a record without a
    # downloadId can't be grouped with anything, so it stands alone under
    # its own queue id.
    by_download = {}
    queue_hashes = set()
    for item in records:
        item_series_id = item.get('seriesId')
        if not item_series_id:
            continue
        dl = (item.get('downloadId') or '').lower()
        if dl:
            queue_hashes.add(dl)
        size = item.get('size') or 0
        sizeleft = item.get('sizeleft')
        if sizeleft is None:
            sizeleft = size
        progress = (1 - (sizeleft / size)) * 100 if size else 0
        key = dl or f'queue:{item.get("id")}'
        c = by_download.get(key)
        if c is None:
            c = by_download[key] = {
                'source': 'queue',
                'queue_ids': [],
                'hash': dl,
                'title': item.get('title'),
                'series_id': item_series_id,
                'episodes': set(),
                'score': 0,
                'progress': progress,
                'order': float('inf'),
            }
        if item.get('id') is not None:
            c['queue_ids'].append(item['id'])
            c['order'] = min(c['order'], item['id'])
        # episodeId is the v3 field; tolerate an episodeIds list too.
        if item.get('episodeId'):
            c['episodes'].add(item['episodeId'])
        for ep_id in (item.get('episodeIds') or []):
            if ep_id:
                c['episodes'].add(ep_id)
        c['score'] = max(c['score'], item.get('customFormatScore') or 0)
        c['progress'] = max(c['progress'], progress)

    by_series = {}
    for c in by_download.values():
        # No episodes resolved means no identity, so no way to tell whether
        # this duplicates anything. Leave it alone.
        if c['episodes']:
            by_series.setdefault(c['series_id'], []).append(c)

    # Fold in the throttled lane, which the queue can't see.
    try:
        deluge_login()
        torrents = get_all_torrents(force=True)
        deluge_ok = True
    except Exception as e:
        log.warning(f'Sonarr queue dedupe: Deluge unreachable, queue-only pass: {e}')
        torrents = {}
        deluge_ok = False
    for h, info in torrents.items():
        if info.get('label') != SONARR_UPG_LABEL:
            continue
        if h.lower() in queue_hashes:
            continue
        # Only in-flight downloads compete for bandwidth. A finished one is
        # the import path's business, and relabeling something that's
        # seeding would risk a hit-and-run.
        progress = info.get('progress') or 0
        if progress >= 99.0:
            continue
        lane_series_id, episodes, score = _sonarr_grab_identity(h)
        if not (lane_series_id and episodes):
            continue
        by_series.setdefault(lane_series_id, []).append({
            'source': 'throttled',
            'queue_ids': [],
            'hash': h.lower(),
            'title': info.get('name'),
            'series_id': lane_series_id,
            'episodes': set(episodes),
            'score': score,
            'progress': progress,
            'order': float('inf'),
        })

    if series_id is not None:
        by_series = {k: v for k, v in by_series.items() if k == series_id}

    removed = 0
    report_list = []
    for group_series_id, items in by_series.items():
        if len(items) <= 1:
            continue
        items.sort(key=_sonarr_dupe_candidate_sort_key)
        keepers, losers = [], []
        for c in items:
            covered_by = next((k for k in keepers if c['episodes'] <= k['episodes']), None)
            if covered_by is None:
                keepers.append(c)
            else:
                losers.append((c, covered_by))
        if not losers:
            continue
        log.info(f'Sonarr queue: series {group_series_id} has {len(items)} in-flight release(s), '
                 f'keeping {len(keepers)} ({", ".join(repr(k["title"]) for k in keepers)})')
        for item, keeper in losers:
            # Per-item try/except: one failed removal (a queue record that
            # vanished between fetch and delete, a Deluge hiccup) must not
            # abort the whole pass and leave every later series duplicated.
            try:
                eps = len(item['episodes'])
                # Same HnR gap as cleanup_radarr_queue_dupes: a queue record
                # survives past its torrent finishing and starting to seed
                # whenever import keeps failing, and removeFromClient=True
                # deletes straight out of Deluge through Sonarr's own
                # download-client integration -- never through
                # remove_torrent()'s guard. Only hard-delete via the client
                # when Deluge doesn't already have this download; once it's
                # a real torrent, drop the queue record only and supersede
                # it instead, same as the throttled-lane case below.
                already_in_deluge = bool(item['hash']) and item['hash'] in torrents
                if dry_run:
                    if item['source'] != 'queue':
                        log.info(f'[dry-run] Sonarr queue: would supersede throttled duplicate "{item["title"]}" '
                                 f'({eps} ep(s), score: {item["score"]}) — covered by "{keeper["title"]}"')
                    elif already_in_deluge:
                        log.info(f'[dry-run] Sonarr queue: would drop stuck queue record and supersede already-downloaded duplicate "{item["title"]}" '
                                 f'({eps} ep(s), score: {item["score"]}) — covered by "{keeper["title"]}"')
                    else:
                        log.info(f'[dry-run] Sonarr queue: would remove duplicate "{item["title"]}" '
                                 f'({eps} ep(s), score: {item["score"]}) — covered by "{keeper["title"]}"')
                elif not deluge_ok and item["source"] == "queue":
                    log.warning(f"Sonarr queue: seeding state unknown, deferring \"{item['title']}\" ({eps} ep(s), score: {item['score']})")
                    continue
                elif item['source'] == 'queue' and already_in_deluge:
                    log.info(f'Sonarr queue: dropping stuck queue record for already-downloaded duplicate "{item["title"]}" '
                             f'({eps} ep(s), score: {item["score"]}) — superseding torrent instead of removing from client')
                    del_r = requests.delete(
                        f'{SONARR_URL}/api/v3/queue/bulk',
                        headers={'X-Api-Key': SONARR_API_KEY},
                        params={'removeFromClient': False, 'blocklist': False},
                        json={'ids': item['queue_ids']},
                        timeout=15
                    )
                    del_r.raise_for_status()
                    supersede_torrent(item['hash'])
                elif item['source'] == 'queue':
                    log.info(f'Sonarr queue: removing duplicate "{item["title"]}" '
                             f'({eps} ep(s), score: {item["score"]}) — covered by "{keeper["title"]}"')
                    del_r = requests.delete(
                        f'{SONARR_URL}/api/v3/queue/bulk',
                        headers={'X-Api-Key': SONARR_API_KEY},
                        params={'removeFromClient': True, 'blocklist': False},
                        json={'ids': item['queue_ids']},
                        timeout=15
                    )
                    del_r.raise_for_status()
                    log_removal(
                        'cleanup_sonarr_queue_dupes', item['hash'], item['title'],
                        'duplicate queue record removed from client',
                        {'sonarr_series_id': group_series_id, 'queue_ids': item['queue_ids'], 'score': item['score']}
                    )
                else:
                    log.info(f'Sonarr queue: superseding throttled duplicate "{item["title"]}" '
                             f'({eps} ep(s), score: {item["score"]}) — covered by "{keeper["title"]}"')
                    supersede_torrent(item['hash'])
                removed += 1
            except Exception as e:
                log.warning(f'Sonarr queue dedupe: could not drop "{item["title"]}": {e}')
        if not dry_run:
            for k in keepers:
                _promote_keeper(k['hash'], torrents)
        if dry_run:
            report_list.append({
                'series_id': group_series_id,
                'keep': [{'title': k['title'], 'score': k['score'], 'episodes': len(k['episodes'])} for k in keepers],
                'would_drop': [
                    {'title': item['title'], 'score': item['score'], 'episodes': len(item['episodes']),
                     'source': item['source'], 'hash': item.get('hash'), 'covered_by': keeper['title']}
                    for item, keeper in losers
                ],
            })
    log.info(f'Sonarr queue cleanup complete{scope}{" (DRY RUN)" if dry_run else ""}: '
             f'{"would remove" if dry_run else "removed"} {removed} duplicate entries')
    if removed and not dry_run:
        record_activity('dedup', f'Sonarr queue: removed {removed} duplicate download(s)')
    return report_list if dry_run else removed


# ── Pushover ─────────────────────────────────────────────────────────────────

def push_configured():
    """True when a push can reach a phone from here (both Pushover credentials are set)."""
    return bool(PUSHOVER_TOKEN and PUSHOVER_USER)


def log_alert_reach():
    """One line at start: can an alert reach a phone, or only the digest page. Never logs a credential."""
    if push_configured():
        log.info('alert reach: alerts can reach a phone (push credentials are present)')
    else:
        log.warning('alert reach: alerts reach only the digest page: no push credentials, nobody is pushed')


def send_pushover(title, message, url=None):
    """A notice that needs nobody: the log only. A phone gets only what needs a person (push_person)."""
    log.info(f'[pushover] not pushed: {title} — {message[:80]}')
    return False


def push_person(title, message, url=None):
    """Fire a Pushover notification. No-op if credentials aren't set. True when Pushover took it."""
    if not push_configured():
        log.info(f'[pushover] skip (no creds): {title} — {message[:80]}')
        return False
    payload = {
        'token': PUSHOVER_TOKEN,
        'user':  PUSHOVER_USER,
        'title': title,
        'message': message[:1024],
    }
    if url:
        payload['url'] = url
    try:
        r = requests.post('https://api.pushover.net/1/messages.json', data=payload, timeout=10)
        if not r.ok:
            log.warning(f'[pushover] HTTP {r.status_code}: {r.text[:200]}')
        return bool(r.ok)
    except Exception as e:
        log.warning(f'[pushover] send failed: {e}')
        return False

# ── importBlocked queue handler ─────────────────────────────────────────────
# Root cause of the dupe wall: Radarr/Sonarr grab an upgrade, download completes,
# but the import fails (ambiguous movieId, "Manual Import required", etc). The
# stuck queue entry gets cleared eventually with no import. Repeat over months
# → wall of dupes seeding in Deluge that nobody knows about.
#
# This poller: every IMPORTBLOCKED_INTERVAL, walk both /api/v3/queue endpoints
# for records with trackedDownloadState=importBlocked. If Radarr/Sonarr has
# already resolved the target (movieId or seriesId+episodeId), try ManualImport
# with the resolved candidate. Otherwise Pushover-notify. Per-downloadId dedupe
# so we don't repeat pushes.

_ib_seen = {}  # downloadId → epoch of last notify

IMPORT_LLM_PENDING = 'LLM advisor still waiting on the local model; will retry'


def _identity_refusal(facts):
    """None when the advisor confirms the match; else the resolver detail. A decision still pending on the local
    model gets IMPORT_LLM_PENDING, which check_import_blocked retries quietly instead of pushing."""
    info = {}
    if _llm_advise('import_identity', facts, 'match', info) == 'match':
        return None
    if info.get('pending'):
        return IMPORT_LLM_PENDING
    return 'LLM advisor did not confirm the match; needs manual review'


IMPORT_NOT_NEEDED = 'nothing to import'
_NOT_NEEDED_RE = re.compile(r'not (?:an? )?(?:custom format )?upgrade|already imported|equal or higher preference'
                            r'|NotQualityUpgrade|NotCustomFormatUpgrade|AlreadyImported', re.I)
_SAMPLE_RE = re.compile(r'sample', re.I)


def _manual_import_candidates(base_url, api_key, record):
    """(candidates, from_folder). By download id first; when the *arr no longer tracks the download (empty answer),
    by the torrent's folder (record['folder']) instead, the way the Manual Import page does. Raises on HTTP errors."""
    r = requests.get(
        f'{base_url}/api/v3/manualimport',
        headers={'X-Api-Key': api_key},
        params={'downloadId': record.get('downloadId'), 'filterExistingFiles': 'true'},
        timeout=20,
    )
    r.raise_for_status()
    candidates = r.json() or []
    if candidates or not record.get('folder'):
        return candidates, False
    r = requests.get(
        f'{base_url}/api/v3/manualimport',
        headers={'X-Api-Key': api_key},
        params={'folder': record['folder'], 'filterExistingFiles': 'true'},
        timeout=60,
    )
    r.raise_for_status()
    return r.json() or [], True


def _rejection_texts(candidate):
    return [' '.join(str(x.get(k) or '') for k in ('reason', 'message')) if isinstance(x, dict) else str(x)
            for x in (candidate.get('rejections') or [])]


def _not_needed_detail(candidates, key, target_id):
    """An IMPORT_NOT_NEEDED detail when every non-sample file for the target is refused only because the library
    already has it (not an upgrade, already imported). None otherwise."""
    mine = [_rejection_texts(c) for c in candidates if (c.get(key) or {}).get('id') == target_id]
    mine = [r for r in mine if not (r and all(_SAMPLE_RE.search(t) for t in r))]
    if mine and all(r and all(_NOT_NEEDED_RE.search(t) for t in r) for r in mine):
        return f'{IMPORT_NOT_NEEDED}: the library already has it ({len(mine)} file(s) not an upgrade or already imported)'
    return None


def _unknown_item_target(base_url, api_key, record, key, candidates):
    """(id, how) for a queue record the arr left unmatched (no movieId/seriesId: "Unable to parse download",
    "Series title mismatch"), or (None, why) when it cannot be told safely. The arr's own parser on the download's
    title names one, and no file in the manual-import preview may name another. Without a parser hit, every file that
    names one must name the same one."""
    named = {((c.get(key) or {}) if isinstance(c, dict) else {}).get('id') for c in candidates or []} - {None}
    parsed = None
    title = str(record.get('title') or '')
    if title:
        try:
            r = requests.get(f'{base_url}/api/v3/parse', headers={'X-Api-Key': api_key}, params={'title': title},
                             timeout=20)
            r.raise_for_status()
            body = r.json()
            parsed = ((body.get(key) or {}) if isinstance(body, dict) else {}).get('id')
        except Exception as e:  # noqa: BLE001
            log.info(f'[importBlocked] parse lookup failed ({type(e).__name__})')
    if parsed:
        if named - {parsed}:
            return None, f'the parser names {key} {parsed}, the files name {sorted(named - {parsed})}'
        return parsed, 'parser'
    if len(named) == 1:
        return next(iter(named)), 'files'
    return None, f'no single {key}: {len(named)} named by {len(candidates)} file(s)'


def _ib_seen_recently(download_id, ttl_hours=24):
    now = time.time()
    for k, ts in list(_ib_seen.items()):
        if now - ts > ttl_hours * 3600:
            _ib_seen.pop(k, None)
    if download_id in _ib_seen:
        return True
    _ib_seen[download_id] = now
    return False

# ── Grab-time identity check (alert-only) ────────────────────────────────────
# Every grab is compared with the series/movie it was grabbed for, so a wrong
# match that auto-imports (no importBlocked stop) still gets noticed. Hard rules
# first, then the model in import_identity's mode (LLM_MODE_IMPORT_IDENTITY, else LLM_DECISIONS). Never removes,
# blocks or relabels anything. GRAB_IDENTITY_CHECK=0 disables it.

def _grab_identity_enabled():
    return (os.environ.get('GRAB_IDENTITY_CHECK', '1') or '').strip().lower() not in ('0', 'false', 'off', 'no')


def _grab_identity_facts(data, source):
    """(facts, item_id) from a Grab payload, built like the importBlocked path. (None, None) when unusable."""
    data = data if isinstance(data, dict) else {}
    release_title = (data.get('release') or {}).get('releaseTitle') or ''
    if source == 'Sonarr':
        item, service = data.get('series') or {}, 'Sonarr'
        # Daily shows carry an air date (Show.2026.10.30), not the series year.
        years = _year_in_title(re.sub(r'(?<!\d)(19|20)\d{2}[.\- ]\d{2}[.\- ]\d{2}(?!\d)', ' ', release_title))
    else:
        item, service = data.get('movie') or {}, 'Radarr'
        years = _year_in_title(release_title)
    if not release_title or not item.get('title'):
        return None, None
    year = item.get('year')
    return ({'service': service, 'queue_title': release_title, 'matched_title': item.get('title'),
             'matched_year': year, 'year_matches': (year in years) if (year and years) else None},
            item.get('id'))


def _grab_alt_titles(source, item_id):
    """Alias titles for a series/movie from the *arr API. [] on any failure."""
    try:
        if not item_id:
            return []
        if source == 'Sonarr':
            r = requests.get(f'{SONARR_URL}/api/v3/series/{item_id}', headers={'X-Api-Key': SONARR_API_KEY}, timeout=5)
            r.raise_for_status()
            body = r.json() or {}
            alts = [a.get('title') for a in (body.get('alternateTitles') or []) if isinstance(a, dict)]
        else:
            r = requests.get(f'{RADARR_URL}/api/v3/movie/{item_id}', headers={'X-Api-Key': RADARR_API_KEY}, timeout=5)
            r.raise_for_status()
            body = r.json() or {}
            alts = [a.get('title') for a in (body.get('alternativeTitles') or []) if isinstance(a, dict)]
            alts.append(body.get('originalTitle'))
        return [a for a in alts if isinstance(a, str) and a.strip()]
    except Exception as e:  # noqa: BLE001
        log.debug(f'grab identity: alt titles fetch failed: {e}')
        return []


def _grab_identity_check(data, source):
    """Check one Grab payload. Alerts (Pushover + activity) when the hard rules flag it and no alias clears it, or
    when the model says mismatch. Never raises."""
    try:
        if not _grab_identity_enabled():
            return
        facts, item_id = _grab_identity_facts(data, source)
        if not facts:
            return
        download_id = (data.get('downloadId') or '').lower()
        action, rule = llm_decide.apply_hard_rules('import_identity', 'match', facts)
        if action != 'match':
            for alt in _grab_alt_titles(source, item_id):
                if llm_decide.apply_hard_rules('import_identity', 'match', dict(facts, matched_title=alt))[0] == 'match':
                    log.info(f"grab identity: {facts['queue_title']} flagged ({rule}) but alias '{alt}' fits")
                    return
        flagged = action != 'match'
        model = None
        if _llm_mode('import_identity') != 'off':
            info = {}
            ret = _llm_advise('import_identity', facts, 'match', info)
            # shadow returns the rules action; the advisor reports the model's own raw answer in info
            model = info.get('llm_action') if 'llm_action' in info else (None if info.get('pending') else ret)
        if not flagged and model != 'mismatch':
            return
        why = rule if flagged else 'model mismatch'
        msg = f"{facts['queue_title']} was grabbed for {facts['matched_title']} ({why}; model={model or 'none'})"
        # tier a: flagged and the model did not say match -> push. b: flagged but model says match, c: model-only
        # mismatch -> activity log only.
        push = flagged and model != 'match'
        if _ib_seen_recently(f'grab-identity:{download_id}'):
            return
        if push:
            send_pushover('Possible wrong match', msg)
        record_activity('identity-grab', f'{source}: {msg}' + ('' if push else ' [log only]'))
    except Exception as e:  # noqa: BLE001
        log.warning(f'grab identity check failed: {e}')


def _start_grab_identity_check(data, source):
    """Fire-and-forget daemon thread; never raises, never delays the caller."""
    try:
        if _grab_identity_enabled():
            threading.Thread(target=_grab_identity_check, args=(data, source), daemon=True).start()
    except Exception as e:  # noqa: BLE001
        log.warning(f'grab identity thread failed: {e}')

# IndexerFlags enum values; Radarr and Sonarr differ (Radarr/Radarr and Sonarr/Sonarr
# src/NzbDrone.Core/Parser/Model/IndexerFlags.cs)
_RADARR_INDEXER_FLAGS = {
    'g_freeleech': 1, 'g_halfleech': 2, 'g_doubleupload': 4, 'ptp_golden': 8, 'ptp_approved': 16,
    'g_internal': 32, 'ahd_internal': 64, 'g_scene': 128, 'g_freeleech75': 256, 'g_freeleech25': 512,
    'ahd_userrelease': 1024, 'nuked': 2048,
}
_SONARR_INDEXER_FLAGS = {
    'freeleech': 1, 'halfleech': 2, 'doubleupload': 4, 'internal': 8, 'scene': 16,
    'freeleech75': 32, 'freeleech25': 64, 'nuked': 128, 'subtitles': 256,
}

def _manual_import_flags(candidate, base_url, api_key, download_id, flag_map):
    """indexerFlags for a ManualImport file: the candidate's own, else the grab history's. 0 on any error."""
    try:
        own = candidate.get('indexerFlags')
        if isinstance(own, int) and not isinstance(own, bool) and own:
            return own
        r = requests.get(
            f'{base_url}/api/v3/history',
            headers={'X-Api-Key': api_key},
            params={'downloadId': download_id, 'eventType': 1, 'pageSize': 10, 'sortKey': 'date', 'sortDirection': 'descending'},
            timeout=20,
        )
        r.raise_for_status()
        records = (r.json() or {}).get('records') or []
        if not records:
            return 0
        newest = max(records, key=lambda x: x.get('date') or '')
        raw = str((newest.get('data') or {}).get('indexerFlags') or '').strip()
        flags = 0
        for tok in raw.split(','):
            tok = tok.strip().lower()
            if tok.isdigit():
                flags |= int(tok)
            elif tok:
                flags |= flag_map.get(tok, 0)
        return flags
    except Exception as e:
        log.info(f'indexerFlags lookup failed for {download_id}: {e}')
        return 0

def _tagged_remux_files(candidates, movie_id):
    """The files of a remux the user asked for: the movie carries the tag `remux`, its library file is no remux of that
    resolution yet, and Radarr refuses the new one only as "not an upgrade" (its profile does not list Remux). Else []."""
    def quality(x):
        return ((x or {}).get('quality') or {}).get('quality') or {}

    def ask(path):
        r = requests.get(f'{RADARR_URL}/api/v3/{path}', headers={'X-Api-Key': RADARR_API_KEY}, timeout=20)
        r.raise_for_status()
        return r.json()
    files = [c for c in candidates if (c.get('movie') or {}).get('id') == movie_id
             and quality(c).get('modifier') == 'remux'
             and _rejection_texts(c) and all(_NOT_NEEDED_RE.search(t) for t in _rejection_texts(c))]
    if len(files) != 1:
        return []
    try:
        movie = ask(f'movie/{movie_id}')
        tagged = {t['id'] for t in ask('tag') if t.get('label') == 'remux'} & set(movie.get('tags') or [])
    except Exception as e:  # noqa: BLE001
        log.warning(f'[importBlocked] Radarr: tag lookup failed ({type(e).__name__})')
        return []
    have = quality(movie.get('movieFile'))
    better = have.get('modifier') != 'remux' or (have.get('resolution') or 0) < (quality(files[0]).get('resolution') or 0)
    return files if tagged and better and (quality(files[0]).get('resolution') or 0) >= (have.get('resolution') or 0) else []


def _try_radarr_manual_import(record):
    download_id = record.get('downloadId') or ''
    movie_id = record.get('movieId')
    if not download_id:
        return False, 'no downloadId'
    try:
        candidates, from_folder = _manual_import_candidates(RADARR_URL, RADARR_API_KEY, record)
    except Exception as e:
        return False, f'manualimport lookup failed: {e}'
    if not movie_id:
        movie_id, how = _unknown_item_target(RADARR_URL, RADARR_API_KEY, record, 'movie', candidates)
        if not movie_id:
            return False, f'no movieId ({how})'
    good = [c for c in candidates if (c.get('movie') or {}).get('id') == movie_id and c.get('rejections') in (None, [])]
    good = good or _tagged_remux_files(candidates, movie_id)
    if not good:
        return False, (_not_needed_detail(candidates, 'movie', movie_id)
                       or f'no clean candidate ({len(candidates)} total, none matched movieId {movie_id})')
    files = []
    for c in good:
        files.append({
            'path': c.get('path'),
            'movieId': movie_id,
            'quality': c.get('quality'),
            'languages': c.get('languages'),
            'releaseGroup': c.get('releaseGroup'),
            'indexerFlags': _manual_import_flags(c, RADARR_URL, RADARR_API_KEY, download_id, _RADARR_INDEXER_FLAGS),
            # An untracked download (folder lookup) has no download id the *arr can resolve, so it is left off.
            **({} if from_folder else {'downloadId': download_id}),
        })
    # LLM identity check before ManualImport
    queue_title = record.get('title') or ''
    matched = good[0].get('movie') or {}
    queue_years = _year_in_title(queue_title)
    year = matched.get('year')
    facts = {'service': 'Radarr', 'queue_title': queue_title, 'matched_title': matched.get('title'), 'matched_year': year, 'year_matches': (year in queue_years) if (year and queue_years) else None, 'files': len(files)}
    refused = _identity_refusal(facts)
    if refused:
        return False, refused
    try:
        cmd = requests.post(
            f'{RADARR_URL}/api/v3/command',
            headers={'X-Api-Key': RADARR_API_KEY, 'Content-Type': 'application/json'},
            json={'name': 'ManualImport', 'files': files, 'importMode': 'copy'},
            timeout=20,
        )
        cmd.raise_for_status()
        return True, f'ManualImport queued for movieId={movie_id}'
    except Exception as e:
        return False, f'ManualImport POST failed: {e}'

def _try_sonarr_manual_import(record):
    download_id = record.get('downloadId') or ''
    series_id = record.get('seriesId')
    episode_id = record.get('episodeId')
    if not download_id:
        return False, 'no downloadId'
    try:
        candidates, from_folder = _manual_import_candidates(SONARR_URL, SONARR_API_KEY, record)
    except Exception as e:
        return False, f'manualimport lookup failed: {e}'
    if not series_id:
        series_id, how = _unknown_item_target(SONARR_URL, SONARR_API_KEY, record, 'series', candidates)
        if not series_id:
            return False, f'no seriesId ({how})'
    good = [c for c in candidates if (c.get('series') or {}).get('id') == series_id and c.get('rejections') in (None, [])]
    if not good:
        return False, (_not_needed_detail(candidates, 'series', series_id)
                       or f'no clean candidate ({len(candidates)} total, none matched seriesId {series_id})')
    files = []
    for c in good:
        files.append({
            'path': c.get('path'),
            'seriesId': series_id,
            'episodeIds': [e.get('id') for e in (c.get('episodes') or [])] or ([episode_id] if episode_id else []),
            'quality': c.get('quality'),
            'languages': c.get('languages'),
            'releaseGroup': c.get('releaseGroup'),
            'indexerFlags': _manual_import_flags(c, SONARR_URL, SONARR_API_KEY, download_id, _SONARR_INDEXER_FLAGS),
            **({} if from_folder else {'downloadId': download_id}),
        })
    # LLM identity check before ManualImport
    queue_title = record.get('title') or ''
    matched = good[0].get('series') or {}
    # Daily shows carry an air date (Show.2026.10.30), not the series year.
    queue_years = _year_in_title(re.sub(r'(?<!\d)(19|20)\d{2}[.\- ]\d{2}[.\- ]\d{2}(?!\d)', ' ', queue_title))
    year = matched.get('year')
    facts = {'service': 'Sonarr', 'queue_title': queue_title, 'matched_title': matched.get('title'), 'matched_year': year, 'year_matches': (year in queue_years) if (year and queue_years) else None, 'files': len(files)}
    refused = _identity_refusal(facts)
    if refused:
        return False, refused
    try:
        cmd = requests.post(
            f'{SONARR_URL}/api/v3/command',
            headers={'X-Api-Key': SONARR_API_KEY, 'Content-Type': 'application/json'},
            json={'name': 'ManualImport', 'files': files, 'importMode': 'copy'},
            timeout=20,
        )
        cmd.raise_for_status()
        return True, f'ManualImport queued for seriesId={series_id}'
    except Exception as e:
        return False, f'ManualImport POST failed: {e}'

# stuck_import (SHADOW ONLY, free layers only): after the rescue gave up and the person was notified, the model picks
# wait / retry_import / ask from classes and an age, and the answer is only logged. STUCK_IMPORT_LLM_MAX new
# questions a pass (default 10; answers are cached 24 h). Nothing here imports, deletes or changes the notification.
STUCK_IMPORT_LLM_MAX_DEFAULT = 10


def _stuck_import_llm_max():
    try:
        return max(0, int(os.environ.get('STUCK_IMPORT_LLM_MAX') or STUCK_IMPORT_LLM_MAX_DEFAULT))
    except ValueError:
        return STUCK_IMPORT_LLM_MAX_DEFAULT


def _import_reason_class(reason):
    s = (reason or '').lower()
    for cls, keys in (('unknown_media', ('unknown series', 'unknown movie', 'not found', 'matched to', 'no match')),
                      ('sample', ('sample',)),
                      ('not_upgrade', ('not an upgrade', 'not a quality upgrade', 'already', 'existing file')),
                      ('quality', ('quality', 'cutoff', 'custom format')),
                      ('no_video', ('no video', 'no files', 'no eligible')),
                      ('disk', ('disk', 'space', 'permission')),
                      ('archive', ('rar', 'archive', 'unpack', 'extract'))):
        if any(k in s for k in keys):
            return cls
    return 'other'


def _import_rescue_class(detail):
    s = (detail or '').lower()
    return ('lookup_failed' if 'lookup failed' in s else 'no_clean_candidate' if 'no clean candidate' in s
            else 'not_needed' if IMPORT_NOT_NEEDED.lower() in s else 'import_failed' if 'post failed' in s
            else 'identity_refused' if ('refus' in s or 'mismatch' in s or 'unsure' in s) else 'other')


def _stuck_import_facts(service, rec, reason, detail):
    """Classes and an age only: no titles, paths, hashes or ids."""
    age = None
    added = rec.get('added')
    if isinstance(added, str) and added:
        try:
            import datetime as _dt
            t = _dt.datetime.fromisoformat(added.replace('Z', '+00:00'))
            age = round((_dt.datetime.now(_dt.timezone.utc) - t).total_seconds() / 3600.0, 1)
        except (ValueError, TypeError):
            age = None
    return {'service': service, 'reason_class': _import_reason_class(reason),
            'rescue_class': _import_rescue_class(detail), 'age_hours': age, 'rules_action': 'ask'}


def _stuck_import_shadow(asks):
    """Ask the model about each import that is still stuck; log only. Run off-thread, after the notification."""
    if not asks or _llm_mode('stuck_import') == 'off':
        return
    cap, asked = _stuck_import_llm_max(), 0
    for facts in asks:
        if asked >= cap:
            break
        qinfo = {}
        try:
            _llm_advise('stuck_import', facts, 'ask', qinfo)
        except Exception as e:  # noqa: BLE001
            log.warning(f'[llm] stuck_import failed: {e}')
            continue
        if qinfo.get('layer') != 'cache':
            asked += 1


# A held download the library already has (every file refused as not an upgrade or already imported) is retired
# instead of pushed as "stuck" every day: NOT_NEEDED_RETIRE=0 turns it off.
NOT_NEEDED_RETIRE = os.environ.get('NOT_NEEDED_RETIRE', '1').strip().lower() not in ('0', 'false', 'off', 'no')


def _only_not_needed_messages(rec):
    """True when the queue record has status messages and every one says the library already has it."""
    msgs = [m for sm in (rec.get('statusMessages') or []) if isinstance(sm, dict) for m in (sm.get('messages') or []) if m]
    return bool(msgs) and all(_NOT_NEEDED_RE.search(str(m)) for m in msgs)


def _retire_not_needed(label, rec):
    """Take a not-needed download out of the arr's queue; nothing is deleted. A torrent in this Deluge is superseded
    (label `superseded`, moved to SEEDING_DIR unless it seeds from the library): it keeps seeding, the arr stops
    listing it, and cleanup_superseded reaps it after SEED_DAYS. A torrent in another Deluge (REMOTE_DOWNLOAD_CLIENTS:
    it seeds there) or a Usenet download keeps its data where it is; only the queue record goes (removeFromClient
    false, never blocklisted). Returns what happened, or None when nothing was done (the caller notifies as before)."""
    if not NOT_NEEDED_RETIRE:
        return None
    download_id = str(rec.get('downloadId') or '')
    proto = str(rec.get('protocol') or '').lower()
    if not download_id:
        return None
    if proto == 'torrent' and not from_remote_client(rec):
        try:
            supersede_torrent(download_id.lower())
        except Exception as e:  # noqa: BLE001
            log.warning(f'[importBlocked] {label}: superseding a not-needed torrent failed ({type(e).__name__})')
            return None
        return 'superseded in Deluge, still seeding'
    if proto in ('torrent', 'usenet'):
        if not _arr_queue_drop(label, download_id, remove_from_client=False, tries=1):
            return None
        return ('removed from the queue, still seeding on the seedbox' if proto == 'torrent'
                else 'removed from the queue, files left in SABnzbd')
    return None


def check_import_blocked():
    """Poll Radarr + Sonarr queues for importBlocked records (and importPending ones held only because the library
    already has them). Auto-resolve, retire what is not needed (_retire_not_needed), or notify."""
    asks = []
    for label, url, key, resolver in [
        ('Radarr', RADARR_URL, RADARR_API_KEY, _try_radarr_manual_import),
        ('Sonarr', SONARR_URL, SONARR_API_KEY, _try_sonarr_manual_import),
    ]:
        if not key:
            continue
        try:
            # Radarr and Sonarr name the "include unknown" queue param differently;
            # each ignores the other's, so send both.
            r = requests.get(
                f'{url}/api/v3/queue',
                headers={'X-Api-Key': key},
                params={
                    'pageSize': 500,
                    'includeUnknownMovieItems': True,
                    'includeUnknownSeriesItems': True,
                },
                timeout=15,
            )
            r.raise_for_status()
            records = r.json().get('records', [])
        except Exception as e:
            log.warning(f'[importBlocked] {label} queue fetch failed: {e}')
            continue
        # importPending with only "not an upgrade" messages never turns into importBlocked: the arr retries it
        # forever. Those are taken only to be retired below, never notified.
        blocked = [rec for rec in records if rec.get('trackedDownloadState') == 'importBlocked'
                   or (rec.get('trackedDownloadState') == 'importPending' and _only_not_needed_messages(rec))]
        for rec in blocked:
            download_id = rec.get('downloadId') or f'noid-{rec.get("id")}'
            title = rec.get('title', '<no title>')
            ok, detail = resolver(rec)
            detail = str(detail or '')
            if ok:
                log.info(f'[importBlocked] {label}: auto-imported "{title}" — {detail}')
                record_activity('import-rescue', f'{label}: auto-imported stuck download "{title}"')
                continue
            if detail == IMPORT_LLM_PENDING:
                # Not stuck yet: the advisor answers on a later pass. No push, and the 24 h dedupe isn't started.
                log.info(f'[importBlocked] {label}: "{title}" waiting on the LLM advisor; retrying next pass')
                continue
            if detail.startswith(IMPORT_NOT_NEEDED):
                done = _retire_not_needed(label, rec)
                if done:
                    log.info(f'[importBlocked] {label}: "{title}" not needed ({detail}); {done}')
                    record_activity('import-not-needed', f'{label}: the library already has "{title}"; {done}')
                    continue
            if rec.get('trackedDownloadState') != 'importBlocked':
                continue
            if _ib_seen_recently(download_id):
                continue
            msgs = rec.get('statusMessages') or []
            reason = '; '.join(m.get('messages', ['?'])[0] for m in msgs if m.get('messages')) or 'unknown'
            log.warning(f'[importBlocked] {label}: notifying — "{title}" ({detail}) — reason: {reason}')
            record_activity('import-stuck', f'{label}: import stuck, needs manual look — "{title}" ({reason})')
            send_pushover(
                title=f'{label} import stuck',
                message=f'{title}\nReason: {reason}\nDetail: {detail}',
                url=f'{url}/activity/queue',
            )
            if _llm_mode('stuck_import') != 'off':
                asks.append(_stuck_import_facts(label, rec, reason, detail))
    if asks:
        _run_llm_shadow('stuck_import', functools.partial(_stuck_import_shadow, asks))

def import_blocked_scheduler():
    # Small warm-up delay so we don't hammer *arr the moment the app boots.
    time.sleep(60)
    while True:
        try:
            check_import_blocked()
        except Exception as e:
            log.error(f'[importBlocked] scheduler tick failed: {e}')
        time.sleep(IMPORTBLOCKED_INTERVAL)

# Newly-added torrents can sit for ~15min before Deluge's own passive retry
# gets them talking to the tracker (comm errors, tracker throttling, or the
# torrent genuinely hasn't registered with the tracker yet). Deluge exposes
# `core.force_reannounce` to trigger an immediate re-announce -- this poller
# finds recently-added torrents stuck in an error/no-peer state and forces
# one, rather than waiting out Deluge's own passive retry interval.
TRACKER_STALL_INTERVAL = int(os.environ.get('TRACKER_STALL_INTERVAL', '300'))  # 3 polls inside the 15min window
TRACKER_STALL_STATES = ['Error', 'Downloading', 'Queued', 'Checking']  # seeding torrents are never fetched
TRACKER_STALL_WINDOW = int(os.environ.get('TRACKER_STALL_WINDOW', '900'))  # only act within 15min of add
TRACKER_STALL_MIN_GAP = 90  # don't re-force the same torrent more than once per this many seconds
_last_reannounce = {}  # torrent hash -> unix timestamp of last forced reannounce
_last_reannounce_lock = threading.Lock()

def check_tracker_stalls():
    resp = session.post(
        f'{DELUGE_URL}/json',
        json={
            'method': 'core.get_torrents_status',
            'params': [{'state': TRACKER_STALL_STATES}, ['name', 'state', 'time_added', 'tracker_status', 'num_peers']],
            'id': 90,
        },
        timeout=DELUGE_BULK_TIMEOUT,
    )
    resp.raise_for_status()
    torrents = resp.json().get('result') or {}
    now = time.time()
    to_reannounce = []
    for torrent_hash, info in torrents.items():
        age = now - info.get('time_added', now)
        if age > TRACKER_STALL_WINDOW:
            continue
        tracker_status = (info.get('tracker_status') or '').lower()
        stalled = (
            info.get('state') == 'Error'
            or 'error' in tracker_status
            or (info.get('num_peers', 0) == 0 and 'announce ok' not in tracker_status and tracker_status != '')
        )
        if not stalled:
            continue
        with _last_reannounce_lock:
            last = _last_reannounce.get(torrent_hash, 0)
            if now - last < TRACKER_STALL_MIN_GAP:
                continue
            _last_reannounce[torrent_hash] = now
        to_reannounce.append((torrent_hash, info.get('name', torrent_hash)))

    if to_reannounce:
        session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.force_reannounce', 'params': [[h for h, _ in to_reannounce]], 'id': 91},
            timeout=10,
        ).raise_for_status()
        for _, name in to_reannounce:
            log.info(f'[trackerStall] forced reannounce: {name}')

    # Prune old entries so the dict doesn't grow forever.
    with _last_reannounce_lock:
        cutoff = now - TRACKER_STALL_WINDOW
        for h in [h for h, ts in _last_reannounce.items() if ts < cutoff]:
            del _last_reannounce[h]

def tracker_stall_scheduler():
    time.sleep(30)
    while True:
        try:
            deluge_login()
            check_tracker_stalls()
        except Exception as e:
            log.error(f'[trackerStall] scheduler tick failed: {e}')
        time.sleep(TRACKER_STALL_INTERVAL)

# ── Stuck downloads (stuck_plan.py holds the logic) ─────────────────────────
# check_tracker_stalls above only looks at torrents in their first 15 minutes. This pass
# looks at every unfinished torrent with a normal sonarr/radarr label that has stopped
# moving, and works up a ladder: reannounce + queue to top, then pause + resume, then
# (STUCK_GIVE_UP_HOURS), only when it could never complete (tracker working, no seeds and a piece no
# peer has, on every pass for the whole window), at any progress: blocklist it in the arr, remove the
# torrent and its files, search again. It also caps the connections of each
# upgrade-lane torrent so the normal lane can get peers.
#   STUCK_AUTOMATION=off  does nothing on the timer (the preview still answers)
#   STUCK_AUTOMATION=dry  (default, and anything unrecognised) logs and records only; no call is
#                         made that changes Deluge or the arr apps, the connection cap included
#   STUCK_AUTOMATION=on   carries the actions out
STUCK_CHECK_INTERVAL = max(60, int(os.environ.get('STUCK_CHECK_INTERVAL', '600')))
STUCK_STATE_PATH = os.environ.get('STUCK_STATE_PATH', '/data/stuck_state.json')
STUCK_FIELDS = ['name', 'label', 'state', 'progress', 'is_finished', 'download_payload_rate',
                'time_since_download', 'active_time', 'max_connections', 'tracker_status', 'tracker_host', 'total_seeds']
_stuck_state = {}          # hash -> ladder entry (stuck_plan); in memory in dry, saved to STUCK_STATE_PATH in on
_stuck_state_loaded = [False]
_stuck_tracker_notified = set()   # tracker hosts already reported as failing (cleared when the host recovers)
_stuck_lock = threading.Lock()
_stuck_logged = set()      # (hash, what) already written to the activity log, so a repeat is not spammed


def stuck_mode(env=None):
    env = os.environ if env is None else env
    mode = (env.get('STUCK_AUTOMATION') or 'dry').strip().lower()
    return mode if mode in ('off', 'dry', 'on') else 'dry'


def _stuck_int(env, name, default, low):
    try:
        return max(low, int(env.get(name, default)))
    except (TypeError, ValueError):
        return default


def stuck_config(env=None):
    env = os.environ if env is None else env
    return stuck_plan.Config(
        stuck_after_min=_stuck_int(env, 'STUCK_AFTER_MIN', 20, 1),
        give_up_hours=_stuck_int(env, 'STUCK_GIVE_UP_HOURS', 6, 1),
        upgrade_max_connections=_stuck_int(env, 'UPGRADE_MAX_CONNECTIONS', 10, 2),
        normal_labels=('sonarr', 'radarr'),
        upgrade_labels=UPGRADE_LANE_LABELS)


def _stuck_load():
    if _stuck_state_loaded[0]:
        return
    _stuck_state_loaded[0] = True
    try:
        with open(STUCK_STATE_PATH) as f:
            data = _json.load(f)
        if isinstance(data, dict):
            _stuck_state.update({h: e for h, e in data.items() if isinstance(e, dict)
                                 and {'step', 'step_at', 'stalled_since'} <= set(e)})
    except (OSError, ValueError):
        pass


def _stuck_save():
    try:
        with open(STUCK_STATE_PATH, 'w') as f:
            _json.dump(_stuck_state, f)
    except OSError as e:
        log.warning(f'[stuck] could not save {STUCK_STATE_PATH}: {e}')


def _stuck_fetch_pieces(torrent_hash):
    """Deluge's per-piece state list for one torrent (3 done, 2 downloading, 1 a peer has it, 0 no peer has it),
    or None. Read-only."""
    try:
        status = _deluge_status_fields(torrent_hash, ['pieces'])
    except Exception as e:
        log.warning(f'[stuck] pieces read failed for {torrent_hash} ({type(e).__name__})')
        return None
    pieces = (status or {}).get('pieces')
    return pieces if isinstance(pieces, list) else None


def _deluge_status_fields(torrent_hash, fields):
    resp = session.post(f'{DELUGE_URL}/json',
                        json={'method': 'core.get_torrent_status', 'params': [torrent_hash, fields], 'id': 91},
                        timeout=30)
    resp.raise_for_status()
    return resp.json().get('result')


def _stuck_zero_pieces(torrents, cfg):
    """{hash: number of pieces no connected peer has} for the stalled 0-seed candidates only. A torrent whose
    pieces cannot be read is left out (unknown)."""
    out = {}
    for h in stuck_plan.piece_check_candidates(torrents, cfg):
        pieces = _stuck_fetch_pieces(h)
        if pieces is not None:
            out[h] = sum(1 for p in pieces if p == 0)
    return out


def _stuck_arr_queue():
    """({hash: {'who', 'ids', 'movieIds', 'episodeIds'}}, {who that could not be read})."""
    out, failed = {}, set()
    for who, url, key, size in (('Sonarr', SONARR_URL, SONARR_API_KEY, 1000), ('Radarr', RADARR_URL, RADARR_API_KEY, 500)):
        if not key:
            continue
        try:
            r = requests.get(f'{url}/api/v3/queue', headers={'X-Api-Key': key}, params={'pageSize': size}, timeout=15)
            r.raise_for_status()
            for item in r.json().get('records') or []:
                h = (item.get('downloadId') or '').lower()
                if not h or item.get('id') is None:
                    continue
                entry = out.setdefault(h, {'who': who, 'ids': [], 'movieIds': [], 'episodeIds': []})
                entry['ids'].append(item['id'])
                if item.get('movieId') is not None:
                    entry['movieIds'].append(item['movieId'])
                if item.get('episodeId') is not None:
                    entry['episodeIds'].append(item['episodeId'])
        except Exception as e:
            log.warning(f'[stuck] {who} queue read failed ({type(e).__name__}); its torrents are left alone')
            failed.add(who)
    return out, failed


def _stuck_search(who, entry):
    base, key = (SONARR_URL, SONARR_API_KEY) if who == 'Sonarr' else (RADARR_URL, RADARR_API_KEY)
    if who == 'Sonarr':
        body = {'name': 'EpisodeSearch', 'episodeIds': sorted(set(entry['episodeIds']))}
        wanted = body['episodeIds']
    else:
        body = {'name': 'MoviesSearch', 'movieIds': sorted(set(entry['movieIds']))}
        wanted = body['movieIds']
    if not wanted:
        return False
    r = requests.post(f'{base}/api/v3/command', headers={'X-Api-Key': key}, json=body, timeout=30)
    r.raise_for_status()
    return True


def _stuck_say(h, what, text):
    """Write an activity line once per (torrent, what)."""
    if (h, what) not in _stuck_logged:
        _stuck_logged.add((h, what))
        record_activity('stuck-downloads', text)


def _stuck_removal_text(action, blocklisted, files):
    return (f'could never complete: 0 seeds, {action.get("zero_pieces")} pieces no peer has, '
            f'for {action.get("never_hours")} h; blocklisted: {blocklisted}; files: {files}')


def _stuck_give_up(action, queue, failed):
    """Step 3: the torrent could never complete. Blocklist in the arr when it is in a queue, remove the torrent and
    its files, search again. Returns a short outcome string."""
    h, name = action['hash'], action['name']
    q = queue.get(h.lower())
    who = q['who'] if q else ('Sonarr' if action['label'].startswith('sonarr') else 'Radarr')
    if not q and who in failed:
        return f'skipped: {who} queue unreadable'
    if q:
        # Never ask the arr to delete from the client (removeFromClient=True): blocklist the release (client
        # untouched), then remove through remove_torrent() so the library guard still applies.
        _arr_blocklist_queue_items(who, q['ids'])
    out = {}
    if remove_torrent(h, remove_data=True, never_finished_ok=True, outcome=out) == DEFERRED:
        record_activity('stuck-downloads', f'Could not remove stuck "{name}" at {action["progress"]:.1f}%: the removal was '
                                           'deferred (status unreadable); it is kept and tried again')
        return 'blocklisted, kept' if q else 'kept'
    files = 'deleted' if out.get('files_deleted') else 'kept by the library guard'
    bl = f'yes, in the {who} queue' if q else 'no (not in an arr queue)'
    record_activity('stuck-downloads', f'Removed stuck "{name}" at {action["progress"]:.1f}%: '
                                       + _stuck_removal_text(action, bl, files))
    if not q:
        return 'removed, not blocklisted'
    try:
        searched = _stuck_search(who, q)
    except Exception as e:
        log.error(f'[stuck] {who} search after removal failed: {type(e).__name__}: {e}')
        record_activity('stuck-downloads', f'{who} search after removing "{name}" failed; {who} will find it on its next search')
        return 'removed; search failed'
    return 'removed and searching' if searched else 'removed; nothing to search'


def _stuck_do(action, mode, queue, failed):
    """Carry out (on) or only describe (dry) one planned action. Returns the outcome string."""
    kind, h, name = action['action'], action['hash'], action['name']
    if mode != 'on':
        return 'dry'
    try:
        if kind == stuck_plan.REANNOUNCE:
            _deluge_rpc('core.force_reannounce', [[h]])
        elif kind == stuck_plan.QUEUE_TOP:
            _deluge_rpc('core.queue_top', [[h]])
        elif kind == stuck_plan.PAUSE:
            deluge_pause_torrent(h)
        elif kind == stuck_plan.RESUME:
            deluge_resume_torrent(h)
        elif kind == stuck_plan.CAP_CONNECTIONS:
            _deluge_rpc('core.set_torrent_options', [[h], {'max_connections': action['max_connections']}])
        elif kind == stuck_plan.UNCAP:
            _deluge_rpc('core.set_torrent_options', [[h], {'max_connections': -1}])
        elif kind == stuck_plan.NOTIFY_LOCAL:
            send_pushover('Download stuck: local problem',
                          f'"{name}" is at {action["progress"]:.1f}% and has not moved for {action["stalled_hours"]} h. '
                          f'Diagnosis: {action["diagnosis"]}. Uncapping, reannouncing and a restart did not help; '
                          'check the port, queue limits and the client. The release is not blocklisted.')
        elif kind == stuck_plan.NOTIFY_TRACKER:
            if action['host'] in _stuck_tracker_notified:
                return 'already reported'
            _stuck_tracker_notified.add(action['host'])
            send_pushover('Tracker failing',
                          f'tracker {action["host"]} failing for {action["count"]} torrent(s). '
                          'Nothing is blocklisted or removed; reannouncing.')
        elif kind == stuck_plan.GIVE_UP:
            return _stuck_give_up(action, queue, failed)
        return 'done'
    except Exception as e:
        log.error(f'[stuck] {kind} "{name}" failed: {type(e).__name__}: {e}')
        if kind == stuck_plan.PAUSE:
            # never leave a torrent paused by us
            try:
                deluge_resume_torrent(h)
            except Exception:
                pass
        return f'error: {type(e).__name__}'


def stuck_pass(now=None, mode=None):
    """One pass. Returns {'mode', 'rows', 'results'} or None when off."""
    mode = stuck_mode() if mode is None else mode
    if mode == 'off':
        return None
    now = time.time() if now is None else now
    cfg = stuck_config()
    deluge_login()
    torrents = get_all_torrents(STUCK_FIELDS, force=True)
    with _stuck_lock:
        if mode == 'on':
            _stuck_load()
        zero_pieces = _stuck_zero_pieces(torrents, cfg)
        actions, new_state, rows = stuck_plan.plan(torrents, _stuck_state, now, cfg, torrent_is_unregistered,
                                                   zero_pieces)
        _stuck_state.clear()
        _stuck_state.update(new_state)
        if mode == 'on':
            _stuck_save()
    failing = {a['host'] for a in actions if a['action'] == stuck_plan.NOTIFY_TRACKER}
    _stuck_tracker_notified.intersection_update(failing)      # a recovered tracker can be reported again later
    ladder = [a for a in actions if a['action'] != stuck_plan.CAP_CONNECTIONS]
    caps = [a for a in actions if a['action'] == stuck_plan.CAP_CONNECTIONS]
    queue, failed = ({}, set())
    if mode == 'on' and any(a['action'] == stuck_plan.GIVE_UP for a in ladder):
        queue, failed = _stuck_arr_queue()
    results = []
    for a in ladder:
        outcome = _stuck_do(a, mode, queue, failed)
        results.append({'hash': a['hash'], 'action': a['action'], 'outcome': outcome})
        what = {'reannounce': 'reannounced', 'queue_top': 'queued to top', 'pause': 'paused', 'resume': 'resumed',
                'give_up': 'removed', 'uncap_connections': 'uncapped',
                'notify_local': 'notified about a local problem with',
                'notify_tracker': 'reported the failing tracker for'}[a['action']]
        prefix = '[dry] would have ' if mode != 'on' else ''
        if a['action'] == stuck_plan.GIVE_UP and mode != 'on':
            _stuck_say(a['hash'], 'dry:give_up', f'[dry] would remove stuck "{a["name"]}" at {a["progress"]:.1f}%: '
                       + _stuck_removal_text(a, 'yes if it is in an arr queue', 'deleted unless the library guard keeps them'))
        elif a['action'] != stuck_plan.GIVE_UP:     # a real give-up writes its own lines
            line = f'{prefix}{what} stuck "{a["name"]}" (step {a.get("step", "-")}; diagnosis: {a["diagnosis"]})'
            if mode != 'on':      # a dry pass re-plans the same action every pass: say it once per torrent and step
                _stuck_say(a['hash'], f'dry:{a["action"]}:{a.get("step", "-")}', line)
            else:
                record_activity('stuck-downloads', line)
    if caps:
        if mode == 'on':
            done = 0
            for a in caps:
                if _stuck_do(a, mode, queue, failed) == 'done':
                    done += 1
            record_activity('stuck-downloads', f'Capped {done} of {len(caps)} upgrade-lane torrent(s) at '
                                               f'{cfg.upgrade_max_connections} connections')
        else:
            for a in caps:
                _stuck_say(a['hash'], 'dry:cap', f'[dry] would cap upgrade-lane torrent "{a["name"]}" at '
                                                 f'{cfg.upgrade_max_connections} connections')
    for r in rows:
        if r.get('status_unknown'):
            _stuck_say(r['hash'], 'status', f'Stuck "{r["name"]}": unrecognised tracker status "{r["tracker_status"]}"; '
                                            'treated as no conclusion')
    stalled = sum(1 for r in rows if r['stalled'])
    # The per-pass summary is log-only: one activity line per pass would bury /digest.
    log.info(f'[stuck] {mode} pass: {sum(1 for r in rows if r["label"] in cfg.normal_labels)} unfinished normal '
             f'torrent(s), {stalled} stalled, {len(ladder)} ladder action(s), {len(caps)} cap(s)')
    return {'mode': mode, 'rows': rows, 'results': results}


def stuck_downloads_scheduler():
    time.sleep(90)
    while True:
        try:
            stuck_pass()
        except Exception as e:
            log.error(f'[stuck] scheduler tick failed: {e}')
        time.sleep(STUCK_CHECK_INTERVAL)


@app.route('/stuck-downloads', methods=['GET'])
def stuck_downloads_preview():
    """Read-only. Each unfinished normal torrent, its ladder step and what the next pass would do."""
    cfg = stuck_config()
    try:
        deluge_login()
        torrents = get_all_torrents(STUCK_FIELDS, force=True)
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Deluge unreadable: {type(e).__name__}'}), 502
    with _stuck_lock:
        state = {h: dict(e) for h, e in _stuck_state.items()}
    _, _, rows = stuck_plan.plan(torrents, state, time.time(), cfg, torrent_is_unregistered,
                                 _stuck_zero_pieces(torrents, cfg))
    return jsonify({
        'ok': True, 'mode': stuck_mode(),
        'config': {'stuck_after_min': cfg.stuck_after_min, 'give_up_hours': cfg.give_up_hours,
                   'upgrade_max_connections': cfg.upgrade_max_connections, 'check_interval_s': STUCK_CHECK_INTERVAL},
        'count': len(rows), 'rows': rows,
        'note': 'preview only; nothing is changed here',
    }), 200

# ── Core upgrade handler ─────────────────────────────────────────────────────

def relabel_download_to_base(download_id, source):
    """Flip a finished download's Deluge label from the '-upgrade' variant back
    to the base one, keyed on the torrent hash (downloadId) directly.

    This deliberately does NOT depend on the title/filename matching the
    supersede step needs — the tag transition is what the user watches, and it
    must fire whenever the completed torrent is present, even if its name has
    punctuation, it's a season pack, or the supersede matcher can't pin the
    "new" torrent. Uses the env-configurable label so a customised
    SONARR_UPGRADE_LABEL / RADARR_UPGRADE_LABEL stays consistent with the grab
    throttle that applied it.

    Returns (result, name):
      'flipped'   — was upgrade-labeled, now base
      'already'   — some other/base label already, nothing to do
      'not_found' — Deluge has no torrent under this hash
    """
    base_label = 'radarr' if source == 'Radarr' else 'sonarr'
    upgrade_label = (SONARR_UPG_LABEL if source == 'Sonarr' else RADARR_UPG_LABEL).lower()
    status = session.post(
        f'{DELUGE_URL}/json',
        json={
            'method': 'core.get_torrent_status',
            'params': [download_id, ['label', 'name', 'max_connections']],
            'id': 93,
        },
        timeout=10,
    ).json().get('result') or {}
    if not status:
        return 'not_found', None
    name = status.get('name', download_id)
    current = (status.get('label') or '').lower()
    if current != upgrade_label:
        log.info(f'{source}: {download_id} ({name}) label is "{current or "(none)"}", '
                 f'not "{upgrade_label}" — no flip needed')
        return 'already', name
    set_torrent_label(download_id, base_label)
    log.info(f'{source}: relabeled {download_id} ({name}) {upgrade_label} → {base_label}')
    # Stuck downloads capped this torrent's connections while it was unfinished; Deluge keeps
    # per-torrent options across a relabel, so lift exactly that cap (-1 = unlimited).
    try:
        if status.get('max_connections') == stuck_config().upgrade_max_connections:
            _deluge_rpc('core.set_torrent_options', [[download_id], {'max_connections': -1}])
            log.info(f'{source}: lifted the connection cap on {download_id} ({name})')
    except Exception as e:
        log.warning(f'{source}: could not lift the connection cap on {download_id}: {type(e).__name__}')
    return 'flipped', name


def incoming_release_names(data, source):
    result = []
    seen = set()
    release = data.get('release')
    if isinstance(release, dict):
        rt = release.get('releaseTitle')
        if isinstance(rt, str) and rt:
            if rt not in seen:
                result.append(rt)
                seen.add(rt)
    if source == 'Radarr':
        movie_file = data.get('movieFile')
    elif source == 'Sonarr':
        movie_file = data.get('episodeFile')
    else:
        movie_file = None
    if isinstance(movie_file, dict):
        sn = movie_file.get('sceneName')
        if isinstance(sn, str) and sn:
            if sn not in seen:
                result.append(sn)
                seen.add(sn)
    st = data.get('sourceTitle')
    if isinstance(st, str) and st:
        if st not in seen:
            result.append(st)
            seen.add(st)
    return result


def _stuck_upgrade_tag_ask(source, is_season_pack, download_id, proper_repack, flip_result, torrents):
    """stuck_upgrade_tag (SHADOW ONLY, free layers only): after the 'tag may be stuck' notification the model picks
    wait / run_sweep / ask; the answer is only logged. Counts and flags, no names or ids. Never raises, never acts."""
    try:
        if _llm_mode('stuck_upgrade_tag') == 'off':
            return
        labels = {SONARR_UPG_LABEL, RADARR_UPG_LABEL}
        facts = {'service': source, 'season_pack': bool(is_season_pack), 'has_download_id': bool(download_id),
                 'proper_repack': bool(proper_repack), 'flip_result': flip_result,
                 'upgrade_labeled': sum(1 for t in (torrents or {}).values() if (t.get('label') or '') in labels),
                 'torrents_known': len(torrents or {}), 'rules_action': 'ask'}
        _run_llm_shadow('stuck_upgrade_tag', lambda: _llm_advise('stuck_upgrade_tag', facts, 'ask', {}))
    except Exception as e:  # noqa: BLE001
        log.warning(f'[llm] stuck_upgrade_tag failed: {e}')


def handle_upgrade_import(data, source):
    _dedup_id = (data.get('downloadId') or '').lower()
    if _dedup_id:
        with _upgrade_dedupe_lock:
            if _dedup_id in _recent_upgrade_download_ids:
                log.info(f'{source}: duplicate upgrade-import for {_dedup_id}, skipping')
                return
            _recent_upgrade_download_ids.add(_dedup_id)
    if source == 'Sonarr':
        episode_file = data.get('episodeFile', {})
        new_path = episode_file.get('path', '')
        new_release_group = (episode_file.get('releaseGroup') or '').lower() or None
        episodes = data.get('episodes', [])
        if not episodes:
            log.warning(f'{source}: no episode info in payload, skipping')
            return
        ep = episodes[0]
        season_num = ep.get('seasonNumber', 0)
        is_season_pack = len(episodes) > 1
        season_term = f"S{season_num:02d}"
        search_term = season_term if is_season_pack else f"S{season_num:02d}E{ep.get('episodeNumber', 0):02d}"
        if is_season_pack:
            log.info(f'{source}: season pack detected ({len(episodes)} episodes), searching by season "{search_term}"')
        series_id = data.get('series', {}).get('id')
        series_title = data.get('series', {}).get('title', '')
        title_variants = get_sonarr_series_titles(series_id) if series_id else {series_title.lower()}

    elif source == 'Radarr':
        movie_file = data.get('movieFile', {})
        new_path = movie_file.get('path', '')
        new_release_group = (movie_file.get('releaseGroup') or '').lower() or None
        movie = data.get('movie', {})
        series_title = movie.get('title', '')
        search_term = str(movie.get('year', ''))
        season_term = None
        is_season_pack = False
        movie_id = movie.get('id')
        title_variants = get_radarr_movie_titles(movie_id) if movie_id else {series_title.lower()}
    else:
        return

    new_filename = new_path.split('/')[-1].rsplit('.', 1)[0] if new_path else ''
    proper_repack = is_proper_repack(new_filename)

    log.info(f'{source}: {"PROPER/REPACK" if proper_repack else "quality upgrade"} imported. New file: "{new_filename}"')
    log.info(f'{source}: looking for superseded torrents matching "{series_title}" {search_term}')

    download_id = (data.get('downloadId') or '').lower()
    remote = from_remote_client(data)
    try:
        deluge_login()
        ensure_label_exists()
        # Flip the '-upgrade' tag back to the base label FIRST, keyed on
        # downloadId — independent of the title/filename matching the supersede
        # step below needs. This flip used to live *after* the "can't identify
        # new torrent" abort, so any match miss (special characters, season
        # packs, or a downloadId/infohash mismatch) aborted before it and left
        # the finished torrent silently stuck wearing '-upgrade'.
        # A seedbox download is not in this Deluge: asking for it only logs a KeyError there.
        flip_result = 'not_found'
        if download_id and not remote:
            flip_result, flip_name = relabel_download_to_base(download_id, source)
            if flip_result == 'flipped':
                record_activity('relabel', f'{source}: "{flip_name}" upgrade → base after import')
        torrents = get_all_torrents(force=True)
    except Exception as e:
        log.error(f'Deluge connection failed: {e}')
        return

    # Identify the new torrent to skip it
    # First try downloadId direct hash lookup (most accurate)
    new_torrent_hash = None
    if download_id and download_id in torrents:
        new_torrent_hash = download_id
        log.info(f'{source}: identified new torrent by downloadId: {new_torrent_hash}')
    elif remote and download_id:
        # Downloaded by the seedbox's Deluge (soft cutover): the new torrent is not in
        # this Deluge at all, so nothing here can be it. Name matching would be wrong
        # here: for a season pack it would pin the OLD home pack as "new" and spare it.
        new_torrent_hash = download_id
        log.info(f'{source}: new torrent {download_id} is on remote client '
                 f'"{data.get("downloadClient")}"; every matching torrent here is the old copy')
    elif is_season_pack and season_term:
        new_torrent_hash = find_season_pack_hash(title_variants, season_term, torrents)
        if not new_torrent_hash:
            log.warning(f'{source}: could not identify season pack torrent, will skip none')
    else:
        candidate_names = incoming_release_names(data, source) + [new_filename]
        for cn in candidate_names:
            new_torrent_hash = find_new_torrent_hash(cn, torrents)
            if new_torrent_hash:
                break
        if not new_torrent_hash:
            log.warning(f'{source}: could not identify new torrent by filename, will skip none')

    if not new_torrent_hash:
        log.warning(f'{source}: aborting supersede — cannot identify new torrent, '
                    f'risk superseding the wrong one')
        # If we also couldn't flip the tag (no torrent under this downloadId),
        # the finished upgrade is stuck wearing '-upgrade' with no automatic
        # recovery — make it loud instead of silent.
        if flip_result == 'not_found':
            upgrade_label = SONARR_UPG_LABEL if source == 'Sonarr' else RADARR_UPG_LABEL
            log.error(f'{source}: STUCK upgrade tag — "{series_title}" {search_term}: no torrent '
                      f'under downloadId "{download_id or "(none)"}", tag not flipped and old copy '
                      f'not superseded')
            record_activity('relabel-stuck',
                            f'{source}: "{series_title}" {search_term} may be stuck as {upgrade_label}')
            send_pushover(
                title=f'{source}: upgrade tag may be stuck',
                message=(f'{series_title} {search_term}\n'
                         f'Import completed but no Deluge torrent matched downloadId '
                         f'"{download_id or "(none)"}", so the "{upgrade_label}" tag could not be '
                         f'flipped back. Check Deluge for a torrent still tagged {upgrade_label}.'),
            )
            _stuck_upgrade_tag_ask(source, is_season_pack, download_id, proper_repack, flip_result, torrents)
        return

    incoming_name = (torrents.get(new_torrent_hash) or {}).get('name') or (incoming_release_names(data, source) or [new_filename])[0]
    proper_repack = proper_repack or is_proper_repack(incoming_name)
    log.info(f'{source}: will skip new torrent {new_torrent_hash}')
    # Fallback flip: if the new torrent was pinned by filename/season (empty or
    # mismatched downloadId) the early downloadId flip was a no-op — flip the
    # matched hash now. Idempotent with the early attempt.
    if flip_result != 'flipped' and new_torrent_hash in torrents:
        try:
            relabel_download_to_base(new_torrent_hash, source)
        except Exception as e:
            log.warning(f'{source}: post-import relabel failed for {new_torrent_hash}: {e}')

    # Find and supersede old torrents. Sweeps everything that matches
    # the title+search_term regardless of label (radarr, sonarr,
    # library-seed, blank) — the point of an upgrade is to replace the
    # old file wherever it came from. Already-superseded is the one
    # skip because it's already in the flow.
    for torrent_hash, info in torrents.items():
        if torrent_hash == new_torrent_hash:
            continue
        if info.get('label') == SUPERSEDED_LABEL:
            continue
        name = info.get('name', '')
        if torrent_matches_any_title(name, title_variants) and search_term.lower() in name.lower():
            # Codec floor: an import of a LOWER-rank codec (e.g. x264) must not
            # supersede or hard-delete an existing HIGHER-rank release of the
            # same title (x265/HEVC) — that's a quality downgrade, not an
            # upgrade. One-directional: same-codec and genuine higher-codec
            # upgrades fall through untouched.
            incoming_codec = codec_rank(incoming_name)
            if incoming_codec and codec_rank(name) > incoming_codec:
                log.info(f'{source}: codec floor — keeping {torrent_hash} - {name}')
                record_activity('supersede-skip', f'{source}: kept "{name}" (codec floor: existing release outranks incoming import "{incoming_name}")')
                continue
            # A repack/proper is only a true immediate replacement (safe to
            # delete outright) when it's from the SAME release group as the
            # torrent it's replacing — a repack from a different group is a
            # different release, not a guaranteed superset, so it goes
            # through the normal supersede path (soft, reversible, cleaned
            # up by cleanup_superseded after SEED_DAYS) like any other
            # quality upgrade. Group is unknown → supersede, never delete;
            # see extract_release_group / new_release_group.
            old_release_group = extract_release_group(name)
            same_group = bool(
                proper_repack and new_release_group and old_release_group
                and new_release_group == old_release_group
            )
            # Same group alone is NOT enough to delete outright. A torrent the
            # tracker still knows about can still take a hit-and-run, and this
            # branch used to remove torrents hours into their seed window --
            # four confirmed HnRs on 2026-08-25 (Fate of the Furious, Sully,
            # Rogue Nation, Disclosure Day), all deleted between 10 and 46
            # hours in. Before the seed-time gate, SEED_DAYS guarded only the
            # soft path; it now guards this one too.
            # Unregistered is necessary but NOT sufficient: a private tracker
            # will unregister a superseded torrent the moment the repack is
            # posted while still enforcing its minimum seed time (The Diplomat
            # S03E02, deleted same-day 2026-09-01 -> HnR). All three conditions
            # -- same group, unregistered, AND seed obligation met -- are
            # required; see should_hard_delete_on_upgrade.
            if should_hard_delete_on_upgrade(info, same_group):
                log.info(f'{source}: immediately deleting {torrent_hash} - {name} '
                         f'(proper/repack, same group "{new_release_group}", tracker: unregistered)')
                record_activity('supersede', f'{source}: deleted "{name}" (replaced by same-group PROPER/REPACK, unregistered at tracker)')
                remove_torrent(torrent_hash)
            else:
                if same_group:
                    reason = 'proper/repack, same group but not safe to hard-delete yet (registered, or seed time not yet met) — seeding on to avoid a hit-and-run'
                elif proper_repack:
                    reason = 'proper/repack, different or unknown group'
                else:
                    reason = 'quality upgrade'
                log.info(f'{source}: superseding {torrent_hash} - {name} ({reason})')
                record_activity('supersede', f'{source}: superseded "{name}" after upgrade import')
                # Remote import (soft cutover): nothing downloads at home, so an
                # unfinished old copy here is labeled but never resumed.
                supersede_torrent(torrent_hash, resume=not remote)

    # Event-driven version of /purge-unstarted-superseded: an upgrade import
    # is exactly when stale duplicates pile up, so sweep the superseded
    # torrents that are merely Queued (not seeding, not transferring) right
    # now instead of waiting for the daily cleanup_scheduler tick. Re-fetch
    # status: the ones we just touched above are 'Moving', not 'Queued', so
    # they're correctly out of scope until they settle.
    try:
        stale = queued_superseded_targets(get_all_torrents(force=True))
        if stale:
            removed, failed = purge_queued_superseded(stale)
            log.info(f'{source}: post-import purge removed {removed} queued superseded torrent(s)')
            if removed:
                record_activity('cleanup', f'{source}: removed {removed} queued superseded torrent(s) after upgrade import')
            if failed:
                log.warning(f'{source}: post-import purge failures: {failed}')
    except Exception as e:
        log.warning(f'{source}: post-import queued-superseded purge failed: {e}')


def handle_import_relabel(data, source):
    """Download event that is NOT an upgrade: the finished torrent can still
    be wearing an -upgrade label — Radarr's old-gap lane and the monthly
    sweep both throttle no-file gap-fills as radarr-upgrade, and those
    imports arrive with isUpgrade=false so handle_upgrade_import never sees
    them. Flip the label back to the base one here, mirroring the
    post-import relabel in handle_upgrade_import."""
    download_id = (data.get('downloadId') or '').lower()
    # A seedbox download is not in this Deluge: asking for it only logs a KeyError there.
    if not download_id or from_remote_client(data):
        return
    try:
        deluge_login()
        result, name = relabel_download_to_base(download_id, source)
        if result == 'flipped':
            record_activity('relabel', f'{source}: "{name}" upgrade → base after gap-fill import')
    except Exception as e:
        log.warning(f'{source}: non-upgrade post-import relabel failed for {download_id}: {e}')


def is_upgrade_sonarr(data):
    """An upgrade only when EVERY episode the grab covers already has a file (one lookup per episode). A pack
    with any missing episode is a new grab, whichever episode is missing (first, last or middle): it is never
    throttled, counted, set Low or dropped as an upgrade, and goes through the offload check like any new grab.
    Owner rule: missing is never held back, so a mixed pack counts as missing. No episodes, an episode without
    an id, or a lookup error is also new (the error is logged by type only). The offload check then routes a pack
    whose only missing episodes are offloaded back to the upgrade path (grab_target_offloaded 'upgrade')."""
    try:
        episodes = data.get('episodes') or []
        if not episodes:
            return False
        for ep in episodes:
            episode_id = ep.get('id') if isinstance(ep, dict) else None
            if not episode_id:
                return False
            r = requests.get(
                f"{SONARR_URL}/api/v3/episode/{episode_id}",
                headers={'X-Api-Key': SONARR_API_KEY},
                timeout=10
            )
            r.raise_for_status()
            if not (r.json() or {}).get('hasFile'):
                return False
        return True
    except Exception as e:  # noqa: BLE001
        log.error(f"Sonarr upgrade check failed: {type(e).__name__}")
        return False

def is_upgrade_radarr(data):
    """
    Return 'upgrade' only when this grab is a genuine upgrade -- i.e. the movie
    already has a file on disk. Otherwise None.

    The '-upgrade' throttle label is reserved for real upgrades. A first-time
    grab of an old catalog title is a NEW download, not an upgrade, and must
    keep the plain 'radarr' label (previously such old, no-file grabs were
    mislabeled '-upgrade' via an 'old_gap' branch -- removed).
    """
    try:
        movie_id = data.get('movie', {}).get('id')
        if not movie_id:
            return None
        r = requests.get(
            f"{RADARR_URL}/api/v3/movie/{movie_id}",
            headers={'X-Api-Key': RADARR_API_KEY},
            timeout=10
        )
        r.raise_for_status()
        movie = r.json()
        if movie.get('hasFile'):
            return 'upgrade'
        return None
    except Exception as e:  # noqa: BLE001
        log.error(f"Radarr upgrade check failed: {type(e).__name__}")
        return None

# How long the grab-time dedupe will wait for the *arr to have written its
# grab history for the download we were just told about. Six tries five
# seconds apart = ~25s of waiting worst case, on a detached daemon thread.
GRAB_DEDUPE_TRIES = int(os.environ.get('GRAB_DEDUPE_TRIES', 6))
GRAB_DEDUPE_DELAY = float(os.environ.get('GRAB_DEDUPE_DELAY', 5))


def dedupe_grabbed_release(source, download_id):
    """Dedupe the throttled lane NOW, scoped to the one movie/series just
    grabbed, instead of waiting for the daily/weekly sweep.

    Why this exists: the *arr relabels a throttled upgrade out of its own
    download-client category (see cleanup_radarr_queue_dupes), which blinds
    the *arr's own QueueSpecification -- so it happily grabs a SECOND
    release of the same film. The scheduled passes do catch that, but a
    duplicate could sit there burning bandwidth for up to a day first. Run
    at grab time the second copy is dropped before it has really started.

    Called only after this grab is confirmed to be sitting in the throttled
    lane, which is what makes it observable to the pass:
      * the torrent exists in Deluge and carries the -upgrade label, so the
        pass's lane scan sees it;
      * its queue record is on its way out (the relabel just happened), and
        while it is still stale-visible the pass's queue_hashes check keeps
        it from being counted twice.
    The remaining race is the *arr's own history: the Grab notification can
    beat the 'grabbed' record being queryable by downloadId, and without
    that record the torrent has no identity and the pass would silently
    skip it. So we POLL for the identity rather than sleeping a guessed
    interval, and if it never resolves we do nothing at all -- an
    unresolvable identity is never grounds for a removal, and the scheduled
    passes remain the backstop for this and for every grab that happened
    while the service was down or whose webhook was missed.

    Never raises: this runs on the webhook thread and must not be able to
    turn a dedupe hiccup into a failed throttle."""
    try:
        if source == 'Radarr' and not RADARR_API_KEY:
            return 0
        if source == 'Sonarr' and not SONARR_API_KEY:
            return 0
        scope = None
        for attempt in range(1, GRAB_DEDUPE_TRIES + 1):
            if source == 'Radarr':
                scope, _ = _radarr_grab_identity(download_id)
            else:
                series_id, episodes, _ = _sonarr_grab_identity(download_id)
                # A seriesId with no episodes resolved is not an identity:
                # the pass compares episode SETS, so it would ignore this
                # torrent anyway. Keep waiting for the per-episode records.
                scope = series_id if episodes else None
            if scope:
                break
            if attempt < GRAB_DEDUPE_TRIES:
                log.info(f'{source}: grab-time dedupe: no grab history for {download_id[:8]} yet '
                         f'(try {attempt}/{GRAB_DEDUPE_TRIES}), waiting')
                time.sleep(GRAB_DEDUPE_DELAY)
        if not scope:
            log.warning(f'{source}: grab-time dedupe: could not resolve {download_id[:8]} to a '
                        f'movie/series, leaving it for the scheduled pass')
            return 0
        if source == 'Radarr':
            removed = cleanup_radarr_queue_dupes(movie_id=scope) or 0
        else:
            removed = cleanup_sonarr_queue_dupes(series_id=scope) or 0
        if removed:
            log.info(f'{source}: grab-time dedupe dropped {removed} duplicate download(s)')
        return removed
    except Exception as e:
        log.error(f'{source}: grab-time dedupe failed for {download_id[:8]}: {type(e).__name__}')
        return 0


GRAB_PRIORITIZE_TRIES = int(os.environ.get('GRAB_PRIORITIZE_TRIES', '6'))
GRAB_PRIORITIZE_DELAY = float(os.environ.get('GRAB_PRIORITIZE_DELAY', '2'))


def prioritize_new_grab(source, download_id):
    """Move a NEW (non-upgrade) Sonarr/Radarr request to the top of the Deluge
    queue (it is a normal-lane torrent). Without this it sits at the FIFO tail
    behind every in-flight download, throttled upgrades included. The Grab
    webhook can beat Deluge registering the hash, so poll get_torrent_status a
    few times before queue_top; if it never appears, do nothing. Never raises:
    errors are logged and swallowed like the other grab-time helpers."""
    try:
        deluge_login()
        for attempt in range(max(1, GRAB_PRIORITIZE_TRIES)):
            status = session.post(
                f'{DELUGE_URL}/json',
                json={'method': 'core.get_torrent_status', 'params': [download_id, ['label']], 'id': 91},
                timeout=10,
            ).json().get('result') or {}
            if status:
                break
            if attempt + 1 < GRAB_PRIORITIZE_TRIES:
                time.sleep(GRAB_PRIORITIZE_DELAY)
        else:
            log.warning(f'{source}: new grab {download_id} never registered in Deluge, not prioritizing')
            return
        session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.queue_top', 'params': [[download_id]], 'id': 92},
            timeout=10,
        )
        log.info(f"{source}: moved new request {download_id} to top of queue")
    except Exception as e:
        log.error(f"{source}: failed to prioritize new grab {download_id}: {e}")



def label_blank_sonarr_grab(download_id):
    """Label a Sonarr grab that has an empty or missing Deluge label as
    'sonarr'. Polls get_torrent_status until the torrent appears, then sets
    the label only if it is blank/missing/whitespace. Never raises."""
    try:
        deluge_login()
        for attempt in range(max(1, GRAB_PRIORITIZE_TRIES)):
            status = session.post(
                f'{DELUGE_URL}/json',
                json={'method': 'core.get_torrent_status', 'params': [download_id, ['label']], 'id': 93},
                timeout=10,
            ).json().get('result') or {}
            if status:
                break
            if attempt + 1 < GRAB_PRIORITIZE_TRIES:
                time.sleep(GRAB_PRIORITIZE_DELAY)
        else:
            log.warning(f'Sonarr: grab {download_id} never registered in Deluge, not labeling')
            return
        lbl = status.get('label')
        if not lbl or not str(lbl).strip():
            ensure_label_exists_named('sonarr')
            set_torrent_label(download_id, 'sonarr')
    except Exception as e:
        log.error(f'Sonarr: failed to label blank grab {download_id}: {type(e).__name__}')


def handle_grab(data, source):
    """
    Fires when Sonarr/Radarr sends a grab to Deluge.
    Check via API if this is an upgrade, then throttle if over 10GB.
    New (non-upgrade) requests are moved ahead of the existing queue.
    """
    download_id = (data.get('downloadId') or '').lower()
    if not download_id:
        log.warning(f"{source}: On Grab but no downloadId, skipping")
        return

    # A Usenet grab has no Deluge torrent: none of the Deluge-only steps below apply to it.
    if sab_hold.is_usenet_id(download_id):
        _start_grab_identity_check(data, source)
        handle_usenet_grab(data, source, download_id)
        return

    # Label blank/missing Sonarr categories before any upgrade logic
    if source == 'Sonarr':
        label_blank_sonarr_grab(download_id)

    _start_grab_identity_check(data, source)

    # Check if this is an upgrade via API since isUpgrade is not in Grab payload
    if source == 'Sonarr':
        upgrade = is_upgrade_sonarr(data)
    else:
        upgrade = is_upgrade_radarr(data)

    if not upgrade:
        offload = drop_offloaded_regrab(data, source, download_id)
        if offload is True:
            return
        if offload != 'upgrade':
            log.info(f"{source}: grab {download_id} is a new release, not throttling")
            prioritize_new_grab(source, download_id)
            return
        # Every missing episode it covers is offloaded: it brings nothing genuinely missing, so it is an upgrade
        # (size rule, advisor, relabel: counted, quota and lane as any upgrade).

    # Only throttle if release is over 10GB
    release = data.get('release') or {}
    raw_size = release.get('size')
    # Sonarr reports size 0 for some releases: that is unknown, not 0 GB. Ask Deluge; if it can't say either,
    # throttle (upgrades are throttled by design; only a known small one runs unthrottled).
    if isinstance(raw_size, (int, float)) and not isinstance(raw_size, bool) and raw_size > 0:
        size_gb = round(raw_size / (1024 ** 3), 2)
    else:
        size_gb = _grab_total_size_gb(download_id)
    title = release.get('releaseTitle') or ''
    tags = _llm_tags(title)
    rules_action = 'allow' if size_gb is not None and size_gb < 10 else 'throttle'
    size_txt = 'unknown size' if size_gb is None else f'{size_gb:.1f}GB'
    facts = {
        'source': source, 'title': title, 'size_gb': size_gb,
        'quality': str(release.get('quality') or '') or None,
        'indexer': release.get('indexer'),
        'group': release.get('releaseGroup') or tags['group'],
        'codec': tags['codec'], 'hdr': tags['hdr'],
        'audio_channels': tags['channels'],
        'candidate_dv_web': tags['dv'] and tags['web'],
        'seed_days': SEED_DAYS,
    }
    vetoed, existing = _hevc_shrink_veto(source, data, download_id, facts, torrent=True)
    if vetoed:
        return
    if _llm_mode('upgrade_gate') != 'off':
        # Only paid for when the advisor will read them (extra *arr/Deluge calls, a short seeders poll).
        facts.update(_upgrade_gate_extra(source, data, download_id, facts, existing=existing))
    llm_info = {}
    action = _llm_advise('upgrade_gate', facts, rules_action, llm_info)
    if llm_info.get('pending'):
        action = rules_action
        up_label = SONARR_UPG_LABEL if source == 'Sonarr' else RADARR_UPG_LABEL
        threading.Thread(target=_late_gate, args=(source, download_id, title, facts, rules_action, up_label),
                         daemon=True, name='llm-late-gate').start()
    if action == 'reject':
        log.warning(f"{source}: LLM rejected upgrade grab {download_id}")
        time.sleep(3)
        try:
            deluge_login()
            remove_torrent(download_id, remove_data=True, quiet_names=True)
            record_activity('llm-reject', f'{source}: upgrade grab {download_id} rejected by LLM advisor')
        except Exception as e:
            log.error(f"{source}: reject failed: {type(e).__name__}")
        return

    if size_gb is not None and size_gb < 10 and action != 'throttle':
        log.info(f"{source}: upgrade grab {download_id} is {size_txt}, under 10GB threshold, not throttling")
        return

    upgrade_label = SONARR_UPG_LABEL if source == 'Sonarr' else RADARR_UPG_LABEL
    log.info(f"{source}: upgrade grab {download_id} is {size_txt}, will label as '{upgrade_label}'")
    # Brief delay to let Deluge register the torrent
    time.sleep(3)
    try:
        deluge_login()
        # Revive-superseded: if this hash is already in Deluge as
        # `superseded` AND fully downloaded, Radarr/Sonarr is re-grabbing a
        # file we already have on disk. Instead of throttling it as an
        # upgrade, flip it back to the active label + kick a rescan so the
        # arr re-imports for free (no bandwidth). The currently-active
        # torrent's Download webhook path handles supersede-on-import.
        existing = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrent_status',
                'params': [download_id, ['label', 'progress', 'save_path']],
                'id': 91,
            },
            timeout=10,
        ).json().get('result') or {}
        existing_label = existing.get('label')
        existing_progress = existing.get('progress') or 0
        existing_save_path = existing.get('save_path') or ''
        # In-flight case: same hash already in Deluge, still downloading, and
        # already labeled as an -upgrade. Means Radarr/Sonarr re-fired the
        # Grab webhook for a throttled download that was already in progress
        # (rare but seen). Sanity-check label + save_path, then bail — nothing
        # else to do since the download is already running.
        if existing_label in (SONARR_UPG_LABEL, RADARR_UPG_LABEL) and existing_progress < 99.0:
            downloads_root = os.environ.get('DOWNLOADS_MOUNT', '/data/Downloads')
            if existing_label != upgrade_label:
                log.warning(
                    f"{source}: in-flight grab {download_id} has wrong upgrade label "
                    f"'{existing_label}' (expected '{upgrade_label}') — correcting"
                )
                ensure_label_exists_named(upgrade_label)
                set_torrent_label(download_id, upgrade_label)
            else:
                log.info(f"{source}: in-flight grab {download_id} already labeled correctly")
            if existing_save_path and not existing_save_path.startswith(downloads_root):
                log.error(
                    f"{source}: in-flight grab {download_id} has a save_path outside the downloads root — "
                    f"investigate"
                )
            # Already in the lane, so still worth a scoped dedupe: a re-fired
            # webhook is a free second chance at a grab whose first webhook
            # was missed or arrived while the service was down.
            dedupe_grabbed_release(source, download_id)
            return
        if existing_label == SUPERSEDED_LABEL and existing_progress >= 99.0:
            base_label = 'sonarr' if source == 'Sonarr' else 'radarr'
            log.warning(
                f"{source}: grab {download_id} matches already-superseded complete torrent — "
                f"reviving with label '{base_label}' and firing rescan"
            )
            ensure_label_exists_named(base_label)
            set_torrent_label(download_id, base_label)
            try:
                if source == 'Radarr':
                    scan_cmd, url, key = 'DownloadedMoviesScan', RADARR_URL, RADARR_API_KEY
                else:
                    scan_cmd, url, key = 'DownloadedEpisodesScan', SONARR_URL, SONARR_API_KEY
                # NOTE: save_path is the Deluge container's view. Radarr/
                # Sonarr must have the same path mounted the same way for
                # the scan to find the file. Our stack has matching mounts
                # (/data/Downloads/... everywhere) so this holds — but if
                # that ever diverges the scan will silently no-op.
                save_path = existing.get('save_path') or ''
                if save_path and key:
                    requests.post(
                        f'{url}/api/v3/command',
                        headers={'X-Api-Key': key},
                        json={'name': scan_cmd, 'path': save_path, 'importMode': 'copy', 'downloadClientId': download_id},
                        timeout=15,
                    )
                    log.info(f"{source}: fired {scan_cmd} for {download_id}")
            except Exception as e:
                log.error(f"{source}: revive rescan failed: {type(e).__name__}")
            return
        ensure_label_exists_named(upgrade_label)
        set_torrent_label(download_id, upgrade_label)
        session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.queue_bottom', 'params': [[download_id]], 'id': 11},
            timeout=10
        )
        log.info(f"{source}: moved {download_id} to bottom of queue")
        # Only now, with the torrent confirmed in the throttled lane, is it
        # visible to the dedupe pass at all -- so this is the earliest point
        # the check can be both immediate and correct. Never raises.
        dedupe_grabbed_release(source, download_id)
        _cap_new_upgrade_grab(source, download_id)
    except Exception as e:
        log.error(f"{source}: failed to label upgrade torrent: {type(e).__name__}")

def ensure_label_exists_named(label):
    resp = session.post(
        f"{DELUGE_URL}/json",
        json={"method": "label.get_labels", "params": [], "id": 2},
        timeout=10
    )
    resp.raise_for_status()
    labels = resp.json().get("result", [])
    if label not in labels:
        session.post(
            f"{DELUGE_URL}/json",
            json={"method": "label.add", "params": [label], "id": 3},
            timeout=10
        )
        log.info(f"Created label: {label}")


class _NoSearch(Exception):
    pass


def _pass_size(limit):
    """Items one bulk-search pass may search: UPGRADE_BATCH_SIZE, or fewer
    when the caller passes the free upgrade-lane slots."""
    return UPGRADE_BATCH_SIZE if limit is None else max(1, min(UPGRADE_BATCH_SIZE, limit))


def radarr_lane_movie_ids():
    """Radarr movieIds that already have a torrent in the throttled upgrade
    lane (either lane label). Raises if Deluge or Radarr history cannot be
    read: a swallowed lookup failure would silently drop a lane movie from the
    set and let the search re-grab it."""
    deluge_login()
    torrents = get_all_torrents(force=True)
    lane_labels = {RADARR_UPG_LABEL, RADARR_UPG_PRIORITY_LABEL}
    ids = set()
    for torrent_hash, info in torrents.items():
        if info.get('label') in lane_labels:
            movie_id, _ = _radarr_grab_identity(torrent_hash, strict=True)
            if movie_id:
                ids.add(movie_id)
    return ids


def radarr_bulk_search(limit=None, missing_only=False):
    """Trigger a bounded yearly-upgrade pass over monitored Radarr movies.
    `limit` (the free upgrade-lane slots) shrinks the pass below
    UPGRADE_BATCH_SIZE so a search can't grab more than the lane can take.

    missing_only=True (the scheduler's missing half, every poll, never
    capped by the lane): only monitored, available movies with no file, walked by
    their own cursor ('radarr_missing'); no lane read (a missing movie is
    never an upgrade). Offloaded movies are still skipped.

    Instead of searching the ENTIRE catalog in one go (which makes Radarr push
    every accepted release to Deluge back-to-back and trips private-tracker
    announce rate limits), each pass searches at most UPGRADE_BATCH_SIZE
    movies: the monitored list is sorted newest-year-first via
    sort_ids_by_year_desc, pick_upgrade_batch walks it from the persisted
    cursor keeping only movies below cutoff (or missing), refresh_and_confirm
    refreshes those and drops any that no longer need it, and the new
    cursor plus a fresh last_run timestamp are persisted back through
    _save_upgrade_state so successive passes walk the whole catalog over time.
    """
    log.info('Running monthly Radarr bulk search for ' + ('missing movies only...' if missing_only else 'upgrades...'))
    state_key = 'radarr_missing' if missing_only else 'radarr'
    try:
        state = _load_upgrade_state()
        entry = state.get(state_key, {}) or {}
        movies_r = requests.get(
            f'{RADARR_URL}/api/v3/movie',
            headers={'X-Api-Key': RADARR_API_KEY},
            timeout=15
        )
        movies_r.raise_for_status()
        monitored = [m for m in movies_r.json() if m.get('monitored')]
        if not monitored:
            log.warning('Radarr bulk search: no monitored movies found, skipping')
            return
        ordered = sort_ids_by_year_desc(monitored)
        movie_ids = [m['id'] for m in ordered]
        # Only movies below cutoff (or missing) are worth a search: at cutoff Radarr rejects every release.
        wanted = {m['id'] for m in monitored
                  if radarr_wants_search(m) and not (missing_only and _radarr_has_file(m))}
        # A movie whose upgrade is already in the throttled lane is invisible
        # to Radarr's own queue check (the relabel hides it), so searching it
        # makes Radarr re-grab the SAME release -- a fresh tracker snatch of a
        # torrent we already hold, with no extra seed time. Skip those.
        # (A missing movie has no upgrade in the lane: nothing to skip.)
        in_lane = set()
        if not missing_only:
            try:
                in_lane = radarr_lane_movie_ids()
            except Exception as e:  # noqa: BLE001
                # Fail closed: without the lane view a search would re-snatch.
                log.error(f'Radarr bulk search: cannot read upgrade lane ({type(e).__name__}); '
                          f'skipping this pass without advancing the cursor')
                return
        batch, next_cursor = pick_upgrade_batch(movie_ids, entry.get('cursor', 0), _pass_size(limit),
                                                wanted, in_lane)
        # Refresh + rescan first, then search only what still needs it after that.
        confirmed = (refresh_and_confirm('radarr', batch, missing_only=True) if missing_only
                     else refresh_and_confirm('radarr', batch))
        if confirmed is None:
            log.warning('Radarr bulk search: refresh failed; skipping this pass without advancing the cursor')
            return
        batch = skip_missing_offloads('Radarr', confirmed, {m['id']: m.get('path') for m in monitored})
        log.info(f'Radarr bulk search: {len(batch)} of {len(wanted)} upgradable movies this pass '
                 f'(cursor -> {next_cursor})')
        try:
            if not batch:
                log.info('Radarr bulk search: nothing left to search after lane filter')
                raise _NoSearch()
            r = requests.post(
                f'{RADARR_URL}/api/v3/command',
                headers={'X-Api-Key': RADARR_API_KEY},
                json={'name': 'MoviesSearch', 'movieIds': batch},
                timeout=30
            )
            r.raise_for_status()
            log.info(f'Radarr bulk search pass ({len(batch)} movies) queued: id {r.json().get("id")}')
        except _NoSearch:
            pass
        except Exception as e:  # noqa: BLE001
            log.error(f'Radarr bulk search pass failed: {type(e).__name__}')
        done = {'cursor': next_cursor, 'last_run': datetime.now(timezone.utc).isoformat()}
        _update_upgrade_state(lambda st: st.__setitem__(state_key, done))
    except Exception as e:  # noqa: BLE001
        log.error(f'Radarr bulk search failed: {type(e).__name__}')

def _reorder_after_relabel(torrents, changed, old_label, recent_label, old_hashes):
    """Apply the strict-lane order after relabel_*_upgrades changed labels.
    `torrents` is the pre-relabel Deluge snapshot, so patch in the new labels
    for the `changed` hashes. Upgrades never get queue_top (see
    reorder_deluge_queue); only unfinished torrents are considered."""
    snap = {h: dict(i) for h, i in torrents.items() if (i.get('progress') or 0) < 100}
    old_set = set(old_hashes)
    for h in changed:
        if h in snap:
            snap[h]['label'] = old_label if h in old_set else recent_label
    reorder_deluge_queue(snap)


def relabel_radarr_upgrades():
    """Check radarr-labeled torrents in Deluge and relabel upgrades."""
    log.info('Relabeling Radarr upgrade torrents...')
    try:
        deluge_login()
        torrents = get_all_torrents(force=True)
        if not torrents:
            return 0
        # Get all radarr-labeled torrents that aren't already upgrade-labeled
        radarr_torrents = {h: i for h, i in torrents.items() if i.get('label') == 'radarr'}
        if not radarr_torrents:
            log.info('No radarr-labeled torrents to check')
            return 0
        # Check each against Radarr API to see if movie already has a file
        r = requests.get(
            f'{RADARR_URL}/api/v3/movie',
            headers={'X-Api-Key': RADARR_API_KEY},
            timeout=15
        )
        r.raise_for_status()
        movies = {m['id']: m for m in r.json()}
        # Get queue to match downloadIds to movieIds
        q = requests.get(
            f'{RADARR_URL}/api/v3/queue',
            headers={'X-Api-Key': RADARR_API_KEY},
            params={'pageSize': 500},
            timeout=15
        )
        q.raise_for_status()
        queue_records = q.json().get('records', [])
        # Map downloadId to movieId
        download_to_movie = {rec['downloadId'].lower(): rec.get('movieId') for rec in queue_records if rec.get('downloadId')}
        relabeled = 0
        relabeled_hashes = []
        priority_hashes = []
        for torrent_hash, info in radarr_torrents.items():
            movie_id = download_to_movie.get(torrent_hash.lower())
            if not movie_id:
                continue
            movie = movies.get(movie_id)
            if movie and movie.get('hasFile'):
                log.info(f'Relabeling upgrade: {info.get("name")}')
                if _is_recent_year(movie.get('year')):
                    ensure_label_exists_named(RADARR_UPG_PRIORITY_LABEL)
                    set_torrent_label(torrent_hash, RADARR_UPG_PRIORITY_LABEL)
                    priority_hashes.append(torrent_hash)
                else:
                    ensure_label_exists_named(RADARR_UPG_LABEL)
                    set_torrent_label(torrent_hash, RADARR_UPG_LABEL)
                    relabeled_hashes.append(torrent_hash)
                relabeled += 1
        if relabeled_hashes or priority_hashes:
            _reorder_after_relabel(torrents, relabeled_hashes + priority_hashes, RADARR_UPG_LABEL, RADARR_UPG_PRIORITY_LABEL, relabeled_hashes)
        log.info(f'Relabeled {relabeled} torrents as radarr-upgrade')
        return relabeled
    except Exception as e:
        log.error(f'Radarr upgrade relabeling failed: {e}')
        return 0

def sonarr_lane_series_ids():
    """Sonarr seriesIds that already have a torrent in the throttled upgrade
    lane (either lane label). The relabel hides those torrents from Sonarr's
    queue, so SeriesSearch would re-grab them. Raises if Deluge or Sonarr
    history cannot be read (fail closed)."""
    deluge_login()
    torrents = get_all_torrents(force=True)
    lane_labels = {SONARR_UPG_LABEL, SONARR_UPG_PRIORITY_LABEL}
    ids = set()
    for torrent_hash, info in torrents.items():
        if info.get('label') in lane_labels:
            series_id, _, _ = _sonarr_grab_identity(torrent_hash, strict=True)
            if series_id:
                ids.add(series_id)
    return ids


def sonarr_bulk_search(limit=None, missing_only=False):
    """Sonarr counterpart of radarr_bulk_search: a bounded yearly-upgrade pass.
    `limit` works the same way (one series can still grab several episodes;
    the grab-time lane cap drops what doesn't fit).

    Each pass searches at most UPGRADE_BATCH_SIZE monitored series (sorted
    newest-first via sort_ids_by_year_desc, walked by pick_upgrade_batch from
    the persisted cursor keeping series with an episode below cutoff or
    missing, then refreshed and re-checked by refresh_and_confirm) instead of
    the entire catalog. Each series is one SeriesSearch {seriesId} (Sonarr runs a
    season search per monitored season, packs allowed), fired back-to-back. The
    new cursor and last_run timestamp are persisted under the 'sonarr' key.

    missing_only=True (the scheduler's missing half, every poll, never
    capped by the lane): only series with a monitored missing episode, walked by their own
    cursor ('sonarr_missing'); no lane read; each series is one
    MissingEpisodeSearch {seriesId, monitored} (Sonarr: monitored, aired episodes
    without a file and not queued, a season search for 2+ in a season), so no
    upgrade is searched.

    A series whose folder holds an offload link for a missing episode is searched
    by its plan instead (skip_missing_offloads / _sonarr_episode_plan): a
    SeasonSearch {seriesId, seasonNumber} per season to search whole and one
    EpisodeSearch {episodeIds} for the rest; its linked episodes are not searched.
    """
    log.info('Running monthly Sonarr bulk search for ' + ('missing episodes only...' if missing_only
                                                          else 'missing/upgrades...'))
    state_key = 'sonarr_missing' if missing_only else 'sonarr'
    try:
        state = _load_upgrade_state()
        entry = state.get(state_key, {}) or {}
        series_r = requests.get(
            f'{SONARR_URL}/api/v3/series',
            headers={'X-Api-Key': SONARR_API_KEY},
            timeout=30
        )
        series_r.raise_for_status()
        monitored = [s for s in series_r.json() if s.get('monitored')]
        if not monitored:
            log.warning('Sonarr bulk search: no monitored series found, skipping')
            return
        ordered = sort_ids_by_year_desc(monitored)
        series_ids = [s['id'] for s in ordered]
        in_lane = set()
        if not missing_only:
            try:
                in_lane = sonarr_lane_series_ids()
            except Exception as e:  # noqa: BLE001
                log.error(f'Sonarr bulk search: cannot read upgrade lane ({type(e).__name__}); '
                          f'skipping this pass without advancing the cursor')
                return
        try:
            wanted = _sonarr_wanted_series_ids(kinds=('missing',)) if missing_only else _sonarr_wanted_series_ids()
        except Exception as e:  # noqa: BLE001
            log.error(f'Sonarr bulk search: cannot read wanted lists ({type(e).__name__}); '
                      f'skipping this pass without advancing the cursor')
            return
        batch, next_cursor = pick_upgrade_batch(series_ids, entry.get('cursor', 0), _pass_size(limit),
                                                wanted, in_lane)
        confirmed = (refresh_and_confirm('sonarr', batch, missing_only=True) if missing_only
                     else refresh_and_confirm('sonarr', batch))
        if confirmed is None:
            log.warning('Sonarr bulk search: refresh failed; skipping this pass without advancing the cursor')
            return
        plans = {}
        batch = skip_missing_offloads('Sonarr', confirmed, {x['id']: x.get('path') for x in monitored},
                                      episode_plan=plans, missing_only=missing_only)
        log.info(f'Sonarr bulk search: {len(batch) + len(plans)} of {len(wanted)} series with '
                 f'{"gaps" if missing_only else "upgrades or gaps"} this pass (cursor -> {next_cursor})')
        commands = []
        for series_id, plan in plans.items():
            commands += [{'name': 'SeasonSearch', 'seriesId': series_id, 'seasonNumber': s} for s in plan['seasons']]
            if plan['episodes']:
                commands.append({'name': 'EpisodeSearch', 'episodeIds': plan['episodes']})
        for series_id in batch:
            commands.append({'name': 'MissingEpisodeSearch', 'seriesId': series_id, 'monitored': True}
                            if missing_only else {'name': 'SeriesSearch', 'seriesId': series_id})
        for body in commands:
            try:
                r = requests.post(
                    f'{SONARR_URL}/api/v3/command',
                    headers={'X-Api-Key': SONARR_API_KEY},
                    json=body,
                    timeout=30
                )
                r.raise_for_status()
            except Exception as e:  # noqa: BLE001
                log.error(f'Sonarr {body["name"]} for series {body.get("seriesId", "(episodes)")} failed: '
                          f'{type(e).__name__}')
        done = {'cursor': next_cursor, 'last_run': datetime.now(timezone.utc).isoformat()}
        _update_upgrade_state(lambda st: st.__setitem__(state_key, done))
    except Exception as e:  # noqa: BLE001
        log.error(f'Sonarr bulk search failed: {type(e).__name__}')

def _sonarr_download_episodes(records):
    """{download id (lower): [episode ids]} from Sonarr queue records: a pack has one record per episode."""
    out = {}
    for rec in records or []:
        dl = rec.get('downloadId')
        ep = rec.get('episodeId')
        if dl and ep and ep not in out.setdefault(dl.lower(), []):
            out[dl.lower()].append(ep)
    return out


def _sonarr_all_have_files(episode_ids, context):
    """(all_have_files, first_episode_json) for a download's episodes, or (None, None) on a lookup error. An
    upgrade only when every episode has a file (B1: a pack with any missing episode is new, never throttled)."""
    first = None
    for episode_id in episode_ids:
        try:
            er = requests.get(f'{SONARR_URL}/api/v3/episode/{episode_id}', headers={'X-Api-Key': SONARR_API_KEY}, timeout=10)
            er.raise_for_status()
            episode = er.json() or {}
        except Exception as e:  # noqa: BLE001
            log.warning(f'Sonarr episode {episode_id} lookup failed{context}: {type(e).__name__}')
            return None, None
        if first is None:
            first = episode
        if not episode.get('hasFile', False):
            return False, first
    return (first is not None), first


def relabel_sonarr_upgrades():
    """Sonarr counterpart of relabel_radarr_upgrades: any 'sonarr'-labeled
    torrent in Deluge whose queue record points at an episode that already
    has a file is an upgrade -- throttle it into the sonarr-upgrade lane and
    push it to the bottom of the queue so it can't starve new releases.

    Radarr can answer 'does this already have a file' from one bulk /movie
    fetch; Sonarr's per-episode hasFile needs a per-episode lookup, so this
    queries only the episodes actually sitting in the queue (small set) via
    the same /api/v3/episode/{id} call is_upgrade_sonarr already uses. A pack
    is an upgrade only when every one of its episodes has a file (same rule as
    is_upgrade_sonarr): one missing episode keeps it in the normal lane.
    """
    log.info('Relabeling Sonarr upgrade torrents...')
    try:
        deluge_login()
        torrents = get_all_torrents(force=True)
        if not torrents:
            return 0
        sonarr_torrents = {h: i for h, i in torrents.items() if i.get('label') == 'sonarr'}
        if not sonarr_torrents:
            log.info('No sonarr-labeled torrents to check')
            return 0
        q = requests.get(
            f'{SONARR_URL}/api/v3/queue',
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'pageSize': 500},
            timeout=15
        )
        q.raise_for_status()
        download_to_episodes = _sonarr_download_episodes(q.json().get('records', []))
        relabeled_hashes = []
        priority_hashes = []
        for torrent_hash, info in sonarr_torrents.items():
            episode_ids = download_to_episodes.get(torrent_hash.lower())
            if not episode_ids:
                continue
            has_file, episode = _sonarr_all_have_files(episode_ids, '')
            if not has_file:      # error, or any episode of the pack missing: not an upgrade
                continue
            # Use the EPISODE's air year (never the series' start year): a show
            # that began in 2015 can still air a brand-new episode this year.
            air_date = episode.get('airDateUtc') or episode.get('airDate')
            try:
                air_year = int(str(air_date)[:4]) if str(air_date).strip() else None
            except (TypeError, ValueError):
                air_year = None
            log.info(f'Relabeling upgrade: {info.get("name")}')
            if _is_recent_year(air_year):
                ensure_label_exists_named(SONARR_UPG_PRIORITY_LABEL)
                set_torrent_label(torrent_hash, SONARR_UPG_PRIORITY_LABEL)
                priority_hashes.append(torrent_hash)
            else:
                ensure_label_exists_named(SONARR_UPG_LABEL)
                set_torrent_label(torrent_hash, SONARR_UPG_LABEL)
                relabeled_hashes.append(torrent_hash)
        if relabeled_hashes or priority_hashes:
            _reorder_after_relabel(torrents, relabeled_hashes + priority_hashes, SONARR_UPG_LABEL, SONARR_UPG_PRIORITY_LABEL, relabeled_hashes)
        relabeled = len(relabeled_hashes) + len(priority_hashes)
        log.info(f'Relabeled {relabeled} torrents as {SONARR_UPG_LABEL}')
        return relabeled
    except Exception as e:
        log.error(f'Sonarr upgrade relabeling failed: {type(e).__name__}')
        return 0

def verify_and_fix_labels(services=('radarr', 'sonarr')):
    """Final safety pass, distinct from relabel_radarr_upgrades/relabel_sonarr_upgrades:
    those two only ever look at torrents ALREADY labeled 'radarr'/'sonarr' and decide
    whether to promote them to the upgrade label. This instead checks EVERY current
    torrent against Radarr/Sonarr's queue by hash and computes what its label should
    be from scratch -- catching two gaps those functions can't: a torrent whose
    grab-time label from Radarr/Sonarr's own Deluge integration never landed at all
    (blank label), and a torrent that only appeared in Deluge after the normal
    relabel pass already ran (a real risk on a fast manual run via skip_waits=1,
    where the wait before relabeling is cut from 5min to 30s).
    """
    log.info(f'Verifying torrent labels for {services}...')
    fixed = []
    try:
        deluge_login()
        torrents = get_all_torrents(force=True)
        if not torrents:
            return fixed
        held = _glacier_held_hashes() | _watch_held_hashes()   # a held download keeps its hold label
        torrents = {h: t for h, t in torrents.items() if h not in held}

        if 'radarr' in services:
            try:
                movies_r = requests.get(f'{RADARR_URL}/api/v3/movie', headers={'X-Api-Key': RADARR_API_KEY}, timeout=15)
                movies_r.raise_for_status()
                movies = {m['id']: m for m in movies_r.json()}
                q = requests.get(f'{RADARR_URL}/api/v3/queue', headers={'X-Api-Key': RADARR_API_KEY}, params={'pageSize': 500}, timeout=15)
                q.raise_for_status()
                download_to_movie = {rec['downloadId'].lower(): rec.get('movieId') for rec in q.json().get('records', []) if rec.get('downloadId')}
                for torrent_hash, info in torrents.items():
                    movie_id = download_to_movie.get(torrent_hash.lower())
                    if not movie_id:
                        continue
                    movie = movies.get(movie_id)
                    if not movie:
                        continue
                    correct_label = RADARR_UPG_LABEL if movie.get('hasFile') else 'radarr'
                    current_label = info.get('label', '')
                    if current_label != correct_label:
                        log.info(f'Verify pass: fixing label on "{info.get("name")}" ({current_label!r} -> {correct_label!r})')
                        set_torrent_label(torrent_hash, correct_label)
                        fixed.append({'name': info.get('name'), 'from': current_label, 'to': correct_label})
            except Exception as e:
                log.error(f'Radarr label verification failed: {e}')

        if 'sonarr' in services:
            try:
                q = requests.get(f'{SONARR_URL}/api/v3/queue', headers={'X-Api-Key': SONARR_API_KEY}, params={'pageSize': 500}, timeout=15)
                q.raise_for_status()
                download_to_episodes = _sonarr_download_episodes(q.json().get('records', []))
                for torrent_hash, info in torrents.items():
                    episode_ids = download_to_episodes.get(torrent_hash.lower())
                    if not episode_ids:
                        continue
                    has_file, _ = _sonarr_all_have_files(episode_ids, ' during verify')
                    if has_file is None:
                        continue
                    correct_label = SONARR_UPG_LABEL if has_file else 'sonarr'
                    current_label = info.get('label', '')
                    if current_label != correct_label:
                        log.info(f'Verify pass: fixing label on "{info.get("name")}" ({current_label!r} -> {correct_label!r})')
                        set_torrent_label(torrent_hash, correct_label)
                        fixed.append({'name': info.get('name'), 'from': current_label, 'to': correct_label})
            except Exception as e:
                log.error(f'Sonarr label verification failed: {e}')
    except Exception as e:
        log.error(f'Label verification pass failed: {e}')
    log.info(f'Label verification complete: fixed {len(fixed)} torrent(s)')
    return fixed

def purge_stalled_upgrade_torrents(label=RADARR_UPG_LABEL):
    """Remove <label> torrents that haven't downloaded more than 5MB.
    Defaults to the Radarr upgrade lane; the Sonarr monthly cycle passes
    SONARR_UPG_LABEL.

    A torrent Deluge itself has put in state 'Queued' is waiting for a free
    slot behind Deluge's own max-active-downloads limit -- that's normal
    operation, not a stall, and total_done is 0 for every queued torrent by
    definition regardless of how healthy it is. Skip those; only a torrent
    Deluge is actually attempting to run and that still has 0 bytes is a
    genuine stall (dead torrent / no seeders). Root-caused 2026-09-26: this
    check used to ignore state entirely and purged the whole queued backlog
    (~260 torrents) the first time this scheduler ran after being wired to
    an hourly loop -- see escalations/plex-automation queue-wipe incident.
    """
    log.info(f'Purging stalled {label} torrents...')
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.get_torrents_status', 'params': [{}, ['name', 'label', 'progress', 'total_done', 'state']], 'id': 6},
            timeout=10
        )
        resp.raise_for_status()
        torrents = resp.json().get('result', {})
        if not torrents:
            return
        to_remove = []
        for h, i in torrents.items():
            if i.get('label') == label:
                if i.get('state') == 'Queued':
                    continue  # waiting for a slot, not stalled -- never purge
                total_done = i.get('total_done', 0)
                if total_done < 5 * 1024 * 1024:  # less than 5MB downloaded
                    log.info(f'Purging stalled upgrade: {i.get("name")} ({total_done/1024/1024:.1f}MB downloaded)')
                    to_remove.append(h)
                else:
                    log.info(f'Skipping in-progress upgrade: {i.get("name")} ({total_done/1024/1024:.1f}MB downloaded)')
        if to_remove:
            # < 5MB partials were never imported: drop their data too (remove_torrent's library guard
            # still keeps anything under a library path or with an unknown save_path).
            purged = [_h for _h in to_remove if remove_torrent(_h, remove_data=True) != DEFERRED]
            log.info(f'Purged {len(purged)} stalled upgrade torrents')
            if purged:
                record_activity('cleanup', f'Purged {len(purged)} stalled {label} torrent(s) (< 5MB downloaded, not queued)')
        else:
            log.info('No stalled upgrade torrents to purge')
    except Exception as e:
        log.error(f'Purge stalled upgrades failed: {e}')

def upgrade_batch_due(entry, now=None):
    """Interval gate for the yearly-upgrade batch passes.

    A service is due when it has never run (no last_run stamp -- first-ever
    poll with empty state), or when at least UPGRADE_BATCH_INTERVAL_DAYS have
    elapsed since its last_run. An unparseable stamp is treated as due rather
    than wedging the scheduler forever. `now` defaults to a naive-UTC clock;
    stamps are persisted in UTC (see radarr_bulk_search / sonarr_bulk_search).
    """
    import datetime
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    last_run = (entry or {}).get('last_run')
    if not last_run:
        return True  # first run: no persisted timestamp yet
    try:
        elapsed_days = (now - datetime.datetime.fromisoformat(last_run)).total_seconds() / 86400.0
    except ValueError:
        return True  # unparseable stamp -> treat as due
    return elapsed_days >= UPGRADE_BATCH_INTERVAL_DAYS

def monthly_search_scheduler():
    """
    Hourly poll, shared radarr+sonarr weekly upgrade quota: at most one
    service runs per poll (they alternate via the persisted 'next_service'
    key so neither starves), and no pass starts once WEEKLY_UPGRADE_QUOTA
    confirmed upgrades have been queued in the rolling 7-day window.

    With the lane cap on, this is a refill, not a standing queue (the owner,
    2026-11-15): a pass runs only while the lane has free slots, and it
    searches at most that many items, so a finished upgrade frees a slot and
    the next poll adds one. Missing items are never held back by upgrade
    activity: every poll first runs the missing half for the service whose
    turn it is (monthly_upgrade_cycle with missing_only=True: monitored
    missing items only, their own cursor, no purge, no relabel, no lane trim,
    no quota, never capped by the free lane slots). The upgrade half then runs
    only while the quota has room and the lane has free slots; with the quota
    spent, the lane full or unreadable (Deluge, or SABnzbd while Usenet
    upgrades are tracked) it is skipped (fail closed), and the turn still
    passes to the other service. An unreadable upgrade state skips the poll. The loop body is guarded, so one
    failed poll is logged by type and the thread keeps going. Each full run is
    the monthly cycle for that service:
    1. Purge stalled <service>-upgrade torrents
    2. Wait 30 minutes
    3. Trigger bulk search
    4. Wait 5 minutes
    5. Relabel new upgrade torrents to the throttled lane, queue them last
    """
    while True:
        try:
            _monthly_search_poll()
        except Exception as e:  # noqa: BLE001 -- one failed poll must not end the scheduler thread
            log.error(f'monthly search poll failed: {type(e).__name__}')
        time.sleep(3600)  # check every hour


def _monthly_search_poll():
    """One poll of monthly_search_scheduler (see there)."""
    # Quota stamps are persisted in UTC (see radarr_bulk_search /
    # sonarr_bulk_search), so compare against a naive-UTC clock.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        state = _load_upgrade_state()
    except UpgradeStateUnreadable:
        log.warning('upgrade state unreadable; skipping this poll')
        return
    quota_entry = weekly_quota_state(state, now)
    capped = UPGRADE_LANE_MAX > 0
    lane = upgrade_lane_count() if capped else None
    # Services run one at a time rather than in parallel so the two
    # bulk searches don't stack announces on the same tracker; the
    # persisted 'next_service' key alternates whose turn it is.
    service = state.get('next_service') or 'radarr'
    if service not in ('radarr', 'sonarr'):
        service = 'radarr'  # corrupted/stale value -> safe default, never pass through
    nxt = 'sonarr' if service == 'radarr' else 'radarr'
    if WEEKLY_UPGRADE_QUOTA - quota_entry['count'] <= 0:
        log.info(f'{service}: weekly upgrade quota exhausted ({quota_entry["count"]}/{WEEKLY_UPGRADE_QUOTA}); '
                 f'upgrade search skipped, searching missing items only')
        monthly_upgrade_cycle(service, missing_only=True)
    elif capped and lane is None:
        log.warning(f'{service}: upgrade lane unreadable (Deluge or SABnzbd); upgrade search skipped, '
                    f'searching missing items only')
        monthly_upgrade_cycle(service, missing_only=True)
    elif capped and lane >= UPGRADE_LANE_MAX:
        log.info(f'{service}: upgrade lane full ({lane}/{UPGRADE_LANE_MAX}); upgrade search skipped, '
                 f'searching missing items only')
        monthly_upgrade_cycle(service, missing_only=True)
    else:
        free = UPGRADE_LANE_MAX - lane if capped else None
        log.info(f'{service}: weekly quota has room ({quota_entry["count"]}/{WEEKLY_UPGRADE_QUOTA})'
                 + (f', {free} free upgrade slot(s) ({lane}/{UPGRADE_LANE_MAX})' if capped else '')
                 + ', searching missing items, then starting monthly cycle')
        monthly_upgrade_cycle(service, missing_only=True)    # never capped by the free lane slots
        monthly_upgrade_cycle(service, limit=free)
    _update_upgrade_state(lambda st: st.__setitem__('next_service', nxt))


def monthly_upgrade_cycle(service, wait_before_search=1800, wait_before_relabel=300, limit=None,
                          missing_only=False):
    """One service's monthly purge → bulk search → relabel pass. `limit`
    (free upgrade-lane slots, from the scheduler) caps the search size.

    missing_only=True (the scheduler runs it every poll, before any upgrade half) runs only the bulk search,
    restricted to monitored missing items: no purge, waits, relabel, lane trim or quota.

    The shared weekly quota only advances on CONFIRMED queued upgrades: the
    integer count returned by the relabel step is recorded via
    record_upgrades_found -- searches merely attempted never touch it."""
    if service == 'sonarr':
        label, bulk_search, relabel = SONARR_UPG_LABEL, sonarr_bulk_search, relabel_sonarr_upgrades
    else:
        label, bulk_search, relabel = RADARR_UPG_LABEL, radarr_bulk_search, relabel_radarr_upgrades
    if missing_only:
        log.info(f'{service}: missing-only search pass')
        bulk_search(missing_only=True)
        return
    log.info(f'{service}: monthly cycle — purging stalled {label} torrents...')
    purge_stalled_upgrade_torrents(label)
    log.info(f'{service}: waiting {wait_before_search}s before bulk search...')
    time.sleep(wait_before_search)
    started = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    if limit is None:
        bulk_search()
    else:
        bulk_search(limit=limit)
    log.info(f'{service}: waiting {wait_before_relabel}s before relabeling upgrades...')
    time.sleep(wait_before_relabel)
    count = relabel()
    enforce_upgrade_lane_cap()
    try:
        state = _load_upgrade_state()
        record_upgrades_found(state, count)
    except UpgradeStateUnreadable:
        log.warning(f'{service}: upgrade state unreadable; {count} relabeled upgrade(s) not added to the weekly quota')
    # Usenet upgrades were counted against the quota at grab time (handle_usenet_grab); they are only added to the
    # summary, never to the quota a second time. Only this service's, grabbed since this cycle's search started
    # (RSS grabs of the same service in that window are included).
    usenet_n = usenet_counted_since(started, service)
    log.info(f'{service}: monthly cycle complete ({count + usenet_n} upgrade(s) confirmed queued against the weekly quota)')


def prioritize_normal_torrents():
    """Every hour, enforce strict queue lanes (policy P1) over unfinished
    torrents: normal sonarr/radarr on top, then recent upgrades
    (*-upgrade-recent), then old upgrades (*-upgrade) at the bottom."""
    log.info('Reordering Deluge queue: normal > recent upgrades > old upgrades...')
    try:
        deluge_login()
        torrents = get_all_torrents(force=True)
        if not torrents:
            return
        unfinished = {h: i for h, i in torrents.items() if (i.get('progress') or 0) < 100}
        if not unfinished:
            log.info('No torrents to reprioritize')
            return
        reorder_deluge_queue(unfinished)
    except Exception as e:
        log.error(f'Queue prioritization failed: {e}')

PRIORITY_FIRST_DELAY = 300


def priority_scheduler():
    """Every hour: retry pending Usenet upgrade drops, trim the upgrade lane to
    its cap, then reorder the queue. Each step is guarded on its own (logged by
    type), so one failure never ends the thread or skips the other steps.
    The first pass runs 5 minutes after start, not an hour: with the container
    restarted more often than hourly the cap never ran (11-15: lane at 256/30)."""
    time.sleep(PRIORITY_FIRST_DELAY)
    while True:
        for step in (usenet_retry_pending_drops, enforce_upgrade_lane_cap, prioritize_normal_torrents):
            try:
                step()
            except Exception as e:  # noqa: BLE001 -- the hourly thread must survive any one step
                log.error(f'priority scheduler step {step.__name__} failed: {type(e).__name__}')
        time.sleep(3600)


LANE_FIELDS = ['name', 'label', 'state', 'progress', 'total_done', 'queue', 'time_added',
               'seeding_time', 'total_uploaded', 'is_finished', 'save_path']
SEED_RETIRE_FIELDS = ['name', 'label', 'state', 'is_finished', 'progress', 'seeding_time',
                      'total_seeds', 'total_uploaded', 'time_since_upload', 'ratio', 'save_path']


# One gate for every decision that admits a grab into the upgrade lane or trims it: the Usenet grab-time gate,
# the Deluge grab-time cap and the lane trim. Held across the whole decision (lane read from Deluge and SABnzbd,
# quota check, then track or drop), so two grabs can never both see the last free slot. Lock order: this lock,
# then _upgrade_state_lock (taken inside _update_upgrade_state), never the reverse. Nothing that holds the state
# lock calls into the lane code, and the state lock is never held across HTTP.
_upgrade_gate_lock = threading.RLock()


def upgrade_lane_count(sab_queue=None):
    """Unfinished upgrade-lane torrents right now, plus the Usenet upgrade jobs in SABnzbd's queue that hold a slot
    (tracked, or waiting to be dropped; one lane across both clients); None when Deluge, SABnzbd or the upgrade
    state can't say. A decision that acts on the count holds _upgrade_gate_lock across this read. `sab_queue`:
    SABnzbd's queue slots the caller read a moment ago under the same lock (saves a second read)."""
    try:
        deluge_login()
        n = len(deluge_trim.lane_torrents(get_all_torrents(LANE_FIELDS, force=True), UPGRADE_LANE_LABELS))
    except Exception as e:  # noqa: BLE001
        log.warning(f'Upgrade lane count failed: {type(e).__name__}')
        return None
    usenet = usenet_lane_count(queue=sab_queue)
    return None if usenet is None else n + usenet


# Torrents a lane trim has decided to remove and is removing right now (outside the gate lock). Another trim
# that plans meanwhile leaves them out, so the two never pick the same torrent or trim twice for one overflow.
# Read and written under _upgrade_gate_lock.
_lane_leaving = set()


def enforce_upgrade_lane_cap(dry_run=False, only=None):
    """Trim the upgrade lane to UPGRADE_LANE_MAX (deluge_trim.upgrade_lane_plan).
    The lane is shared with Usenet: the Usenet upgrade jobs in SABnzbd's queue take their slots first (they
    can't be dropped here), and Deluge gets the rest. When the Usenet share can't be read (SABnzbd or the state
    file), nothing is dropped this pass (n4: a trim that ignored Usenet would let the lane sit over the cap).
    Only untouched torrents (0 bytes) go, and their files are left alone: there
    are none to free, and a keep-data removal can't take a cross-seed's files.
    `only` (a hash) limits removal to that one torrent: the grab-time check.
    The plan is made under _upgrade_gate_lock; the removals (slow Deluge calls) run after it is released, with the
    hashes in _lane_leaving so a concurrent plan skips them. Until a removal lands, lane reads still count the
    torrent (it is still in Deluge), which errs toward a full lane.
    Never raises; returns a summary for the endpoint and tests."""
    out = {'cap': UPGRADE_LANE_MAX, 'dry_run': dry_run, 'lane': 0, 'kept': 0, 'usenet': 0,
           'drop': [], 'removed': 0, 'deferred': 0}
    if UPGRADE_LANE_MAX <= 0:
        return out
    with _upgrade_gate_lock:
        try:
            deluge_login()
            torrents = get_all_torrents(LANE_FIELDS, force=True)
        except Exception as e:  # noqa: BLE001
            log.error(f'Upgrade lane cap: Deluge read failed: {type(e).__name__}')
            out['error'] = f'Deluge read failed: {type(e).__name__}'
            return out
        usenet = usenet_lane_count()
        if usenet is None:
            log.warning('Upgrade lane cap: the Usenet share of the lane is unreadable; dropping nothing this pass')
            out['error'] = 'usenet lane unreadable'
            return out
        planned = {h: t for h, t in torrents.items() if h not in _lane_leaving}
        keep, drop = deluge_trim.upgrade_lane_plan(
            planned, UPGRADE_LANE_MAX, UPGRADE_LANE_LABELS,
            (SONARR_UPG_PRIORITY_LABEL, RADARR_UPG_PRIORITY_LABEL), reserved=usenet)
        out['usenet'] = usenet
        out['lane'], out['kept'] = len(keep) + len(drop) + usenet, len(keep)
        if only is not None:
            drop = [h for h in drop if h == only]
        out['drop'] = [{'hash': h, 'name': torrents[h].get('name'), 'label': torrents[h].get('label'),
                        'state': torrents[h].get('state')} for h in drop]
        if dry_run or not drop:
            return out
        _lane_leaving.update(drop)
    try:
        for h in drop:
            try:
                r = remove_torrent(h, remove_data=False, info=torrents[h])
            except Exception as e:  # noqa: BLE001
                log.warning(f'Upgrade lane cap: removing {h} failed: {type(e).__name__}')
                continue
            if r == DEFERRED:
                out['deferred'] += 1
            else:
                out['removed'] += 1
    finally:
        with _upgrade_gate_lock:
            _lane_leaving.difference_update(drop)
    if out['removed']:
        log.info(f"Upgrade lane cap: dropped {out['removed']} untouched upgrade torrent(s); "
                 f"lane {out['lane'] - out['removed']}/{UPGRADE_LANE_MAX}")
        record_activity('cleanup', f"Upgrade lane over its cap of {UPGRADE_LANE_MAX}: dropped "
                                   f"{out['removed']} untouched upgrade torrent(s) (0 bytes downloaded)")
    return out


def _cap_new_upgrade_grab(source, download_id):
    """Grab-time half of the lane cap: an upgrade that lands in a full lane is
    dropped at once instead of waiting an hour. Takes the same gate lock as the
    Usenet gate (through enforce_upgrade_lane_cap). Part of the Deluge lane cap, so
    USENET_UPGRADE_THROTTLE does not switch it off (also used by the late LLM
    throttle in _late_gate). Never raises."""
    try:
        res = enforce_upgrade_lane_cap(only=download_id)
        if res.get('removed'):
            log.info(f"{source}: upgrade lane full ({res['kept'] + res.get('usenet', 0)}/{UPGRADE_LANE_MAX} kept); "
                     f"dropped new grab {download_id}")
    except Exception as e:  # noqa: BLE001
        log.warning(f'{source}: lane cap check for {download_id} failed: {type(e).__name__}')


# ── Usenet half of the upgrade throttle ──────────────────────────────────────
# Deluge throttles an upgrade by label and queue position, drops the overflow with the lane cap and counts it
# against the weekly quota when the relabel step confirms it. A SABnzbd job has no label to throttle by, so the
# same three rules are applied at grab time (handle_usenet_grab): one shared weekly quota (the same 'quota'
# entry of the upgrade state file), one shared lane (Deluge lane + the Usenet jobs in SABnzbd's queue that are
# tracked here or waiting to be dropped), and SABnzbd Low priority standing in for "queue_bottom". An upgrade
# with no room is removed from the *arr's queue and SABnzbd (removeFromClient=true, blocklist=false,
# skipRedownload=true), so a later pass can find it again. A new or missing release is never touched.
#
# SABnzbd fact this design rests on (4.5.3, nzbqueue.__set_priority; probe sab-resume): a priority change on a
# Paused job sets it Queued (it starts downloading), and change_cat applies the new category's priority the same
# way. An unchanged priority changes nothing.
#
# Watch hold (WATCH_HOLD on: the *arr adds every job Paused, watch_hold.classify_usenet decides it):
# - the gate never sets the priority of a Paused job, never resumes one and never changes a job's category;
#   a tracked job that is Paused gets Low from the watch hold's own resume (WatchIO.resume sets Low first for a
#   lane member) or after its move (WatchIO.set_label re-asserts Low only on a job that is running);
# - while the gate decides a job (throttle on: from the gate call, after is_upgrade, the size rule and the offload
#   check, to its end, including the drop's first attempt), while an offloaded re-grab is being dropped, and while
#   a drop is pending, WatchIO.throttle_holds(h) is true and classify_usenet leaves the job alone: no move, no
#   resume. A missing or new release is never held this way. The stale clock restarts when the gate lock is taken;
#   the gate section is also marked in the state (usenet_deciding), so a restart in the middle is re-decided by
#   the next retry pass (5 minutes after start, then hourly);
# - a no-room job is paused (if running), its drop is persisted in usenet_pending_drop in the same locked write
#   that decided it, and then it is dropped: through the *arr (queue delete as above), or, when it is already in
#   the watch-hold category (the *arr can no longer list it), by a SABnzbd queue delete (no history entry, so
#   nothing is marked failed or blocklisted). A drop that fails stays pending: paused, never counted against the
#   quota, holding its lane slot while it is in SABnzbd's queue, retried every hour (priority_scheduler, at most
#   USENET_RETRY_ARR_MAX *arr attempts per pass, oldest first) and re-paused by every lane read if anything
#   resumed it. After USENET_PENDING_ARR_TRIES failed hourly *arr attempts the *arr is not asked again: a job
#   still Paused in SABnzbd's queue is deleted there directly (no history entry, not blocklisted).
# USENET_UPGRADE_THROTTLE=0 switches all of this off; pending drops are then released (a job the gate paused is
# resumed only if it is still Paused and not in the watch-hold category) and the watch hold takes the jobs back.
USENET_LOW_PRIORITY = -1
USENET_COUNTED_KEEP_DAYS = 8
USENET_DECIDING_STALE_S = 600
USENET_PENDING_WARN_S = 86400
USENET_PENDING_ARR_TRIES = 3    # hourly *arr attempts for a pending drop before SABnzbd deletes the job directly
USENET_RETRY_ARR_MAX = 10       # *arr attempts per hourly pass (interrupted re-decides, then oldest pending); rest wait
USENET_STATE_BACKOFF_S = 60     # the watch hold skips the state file this long after an unreadable read
_usenet_state_lock = _upgrade_state_lock
_usenet_memo_lock = threading.Lock()
_usenet_deciding = {}       # nzo id -> [handlers deciding it now, monotonic start]
_offload_hold_mem = set()    # nzo ids of an offloaded re-grab neither the arr nor SABnzbd removed (memory only, until restart)
_usenet_pending_mem = {}    # nzo id -> pending-drop entry the state file could not take (save failed)
_usenet_warned = {}         # warning key -> monotonic time it was last logged
_usenet_state_bad_until = [0.0]   # monotonic time until which the watch hold does not read the state file (M)
_usenet_last_held = [frozenset()]  # pending-drop | deciding-marker ids of the watch hold's last good state read


def _usenet_throttle_on():
    """USENET_UPGRADE_THROTTLE is not 0 (the kill switch, read on every call)."""
    return os.environ.get('USENET_UPGRADE_THROTTLE', '1').strip().lower() not in ('0', 'false', 'off', 'no')


def _usenet_throttle_sab():
    """The SABnzbd client when the Usenet upgrade throttle applies: SABNZBD_URL and SABNZBD_API_KEY are set and
    USENET_UPGRADE_THROTTLE is not 0."""
    if not _usenet_throttle_on():
        return None
    return _watch_sab()


def _usenet_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _usenet_once_per(key, every_s=3600):
    """True at most once per `every_s` for `key` (rate-limits a repeated warning)."""
    now = time.monotonic()
    with _usenet_memo_lock:
        last = _usenet_warned.get(key)
        if last is not None and now - last < every_s:
            return False
        _usenet_warned[key] = now
        return True


def _usenet_deciding_enter(download_id):
    now = time.monotonic()
    with _usenet_memo_lock:
        ent = _usenet_deciding.get(download_id)
        if ent is None:
            ent = _usenet_deciding[download_id] = [0, now]
        elif now - ent[1] > USENET_DECIDING_STALE_S:
            ent[1] = now        # stale clock restarted; the count of handlers still inside is kept
        ent[0] += 1


def _usenet_deciding_touch(download_id):
    """Restart the stale clock of a job being decided (the gate, once it holds the gate lock), so a long wait for
    the lock does not let the watch hold act in the middle of the decision."""
    with _usenet_memo_lock:
        ent = _usenet_deciding.get(download_id)
        if ent is not None:
            ent[1] = time.monotonic()


def _usenet_deciding_mark(download_id, source, on):
    """Persist (on) or clear the marker of a gate decision in progress (state usenet_deciding), so a restart in the
    middle of it is re-decided by usenet_retry_pending_drops. An unreadable state is skipped: the gate itself then
    fails closed."""
    def mark(st):
        cur = dict(st.get('usenet_deciding') or {})
        if on:
            cur[download_id] = {'source': source, 'since': _usenet_now().isoformat()}
        elif cur.pop(download_id, None) is None:
            return
        st['usenet_deciding'] = cur
    try:
        _update_upgrade_state(mark)
    except UpgradeStateUnreadable:
        pass


def _usenet_deciding_exit(download_id):
    with _usenet_memo_lock:
        ent = _usenet_deciding.get(download_id)
        if ent is not None:
            ent[0] -= 1
            if ent[0] <= 0:
                _usenet_deciding.pop(download_id, None)


def usenet_deciding(download_id):
    """A grab handler is deciding this job right now (an entry older than USENET_DECIDING_STALE_S is ignored)."""
    h = str(download_id or '').lower()
    with _usenet_memo_lock:
        ent = _usenet_deciding.get(h)
        return ent is not None and time.monotonic() - ent[1] <= USENET_DECIDING_STALE_S


def usenet_counted_since(stamp, service=None):
    """How many Usenet upgrades were counted against the quota at or after `stamp` (naive-UTC ISO), for the cycle
    summary; only those grabbed by `service` ('radarr'/'sonarr') when given. 0 when the state can't be read."""
    try:
        with _upgrade_state_lock:
            st = _load_upgrade_state()
    except UpgradeStateUnreadable:
        return 0
    counted = st.get('usenet_counted') or {}
    src = st.get('usenet_counted_src') or {}
    return sum(1 for h, t in counted.items()
               if str(t) >= stamp and (service is None or src.get(h) == service))


def _slot_paused(slot):
    return str((slot or {}).get('status') or '').strip().lower() == 'paused'


def _usenet_slot(sab, download_id, queue=None):
    """(status, slot, slots) for one nzo id: 'ok' (in SABnzbd's queue), 'gone' (SABnzbd answered, the job is not
    queued) or 'unreadable'. `queue`: slots already read."""
    try:
        slots = sab.queue() if queue is None else queue
    except Exception as e:  # noqa: BLE001
        log.warning(f'Usenet upgrade {download_id}: SABnzbd queue read failed: {type(e).__name__}')
        return 'unreadable', None, None
    for s in slots or []:
        if str(s.get('nzo_id') or '').lower() == download_id:
            return 'ok', s, slots
    return 'gone', None, slots


def _usenet_set_low(sab, download_id, slot):
    """Set a RUNNING queued job to Low. A Paused job is left alone (a priority change would resume it, see the
    block comment): it is the watch hold's to classify, or a pending drop. An unknown slot is left alone too; the
    next lane read re-asserts Low (usenet_lane_count). True when the job is at Low now. Before a change the one
    slot is read again: a pause since the caller's read must stay a pause (D)."""
    if slot is None or _slot_paused(slot):
        return False
    if str(slot.get('priority') or '').strip().lower() == 'low':
        return True
    status, slot, _ = _usenet_slot(sab, str(download_id).lower())
    if status != 'ok' or _slot_paused(slot):
        return False
    if str(slot.get('priority') or '').strip().lower() == 'low':
        return True
    try:
        sab.set_priority(download_id, USENET_LOW_PRIORITY)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f'Usenet upgrade {download_id}: setting Low priority failed: {type(e).__name__}')
        return False


def _usenet_pending_tries(ent):
    """Failed hourly *arr attempts recorded on a pending-drop entry (0 when absent or not a number)."""
    n = (ent or {}).get('arr_tries')
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0


def _usenet_pending_bump(download_id):
    """Count one failed hourly *arr attempt on a pending drop (state and memory mirror; each where present)."""
    def bump(st):
        cur = dict(st.get('usenet_pending_drop') or {})
        if download_id in cur:
            cur[download_id] = dict(cur[download_id], arr_tries=_usenet_pending_tries(cur[download_id]) + 1)
            st['usenet_pending_drop'] = cur
    with _usenet_memo_lock:
        ent = _usenet_pending_mem.get(download_id)
        if ent is not None:
            _usenet_pending_mem[download_id] = dict(ent, arr_tries=_usenet_pending_tries(ent) + 1)
    try:
        _update_upgrade_state(bump)
    except UpgradeStateUnreadable:
        pass


def _usenet_pending_clear(download_id):
    with _usenet_memo_lock:
        _usenet_pending_mem.pop(download_id, None)

    def clear(st):
        cur = dict(st.get('usenet_pending_drop') or {})
        if cur.pop(download_id, None) is not None:
            st['usenet_pending_drop'] = cur
    try:
        _update_upgrade_state(clear)
    except UpgradeStateUnreadable:
        pass        # left for the next lane read, which prunes a pending job that is gone from SABnzbd's queue


def _usenet_pause(sab, download_id):
    """Pause a pending-drop job. Its entry is marked paused_by_gate BEFORE the pause, so a kill-switch release
    never leaves paused a job the gate paused (a failed pause makes it resume a running job: a no-op)."""
    def mark(st):
        cur = dict(st.get('usenet_pending_drop') or {})
        if download_id in cur and not cur[download_id].get('paused_by_gate'):
            cur[download_id] = dict(cur[download_id], paused_by_gate=True)
            st['usenet_pending_drop'] = cur
    with _usenet_memo_lock:
        if download_id in _usenet_pending_mem:
            _usenet_pending_mem[download_id] = dict(_usenet_pending_mem[download_id], paused_by_gate=True)
    try:
        _update_upgrade_state(mark)
    except UpgradeStateUnreadable:
        pass
    try:
        sab.pause(download_id)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f'Usenet upgrade {download_id}: pause failed: {type(e).__name__}')
        return False


def usenet_lane_count(queue=None):
    """Usenet upgrade jobs in SABnzbd's queue that hold a lane slot: the tracked ones (usenet_lane) and the ones
    waiting to be dropped (usenet_pending_drop and its in-memory mirror). A finished, failed or vanished job
    leaves the lane here (pruned from the state; only what this read saw, so a job tracked during the SABnzbd
    call stays). It also puts back what a restart or a race undid: a running pending-drop job is paused again,
    and a running lane member at Normal or High is set Low (n3). 0 when the throttle is off or nothing is
    tracked; None when SABnzbd or the state file can't be read. `queue`: slots the caller just read."""
    sab = _usenet_throttle_sab()
    if sab is None:
        return 0
    try:
        st = _load_upgrade_state()
        lane = dict(st.get('usenet_lane') or {})
        pending = dict(st.get('usenet_pending_drop') or {})
        with _usenet_memo_lock:
            mem = set(_usenet_pending_mem)
        if not (lane or pending or mem):
            return 0
        slots = sab.queue() if queue is None else queue      # no lock held across the SAB call
    except Exception as e:  # noqa: BLE001
        log.warning(f'Usenet upgrade lane count failed: {type(e).__name__}')
        return None
    by_id = {str(s.get('nzo_id') or '').lower(): s for s in slots or []}
    gone_lane = [h for h in lane if h not in by_id]
    gone_pending = [h for h in pending if h not in by_id]
    if gone_lane or gone_pending:
        def prune(cur_st):
            cur = dict(cur_st.get('usenet_lane') or {})
            for h in gone_lane:
                cur.pop(h, None)
            cur_st['usenet_lane'] = cur
            if gone_pending:
                cur = dict(cur_st.get('usenet_pending_drop') or {})
                for h in gone_pending:
                    cur.pop(h, None)
                cur_st['usenet_pending_drop'] = cur
        try:
            _update_upgrade_state(prune)
        except UpgradeStateUnreadable:
            return None
    with _usenet_memo_lock:
        for h in [h for h in mem if h not in by_id]:
            _usenet_pending_mem.pop(h, None)
    held = (set(pending) | mem) & set(by_id)
    members = held | (set(lane) & set(by_id))
    for h in sorted(members):
        s = by_id[h]
        if _slot_paused(s):
            continue
        if h in held:
            _usenet_pause(sab, h)
        elif str(s.get('priority') or '').strip().lower() in ('normal', 'high'):
            _usenet_set_low(sab, h, s)
    return len(members)


def _usenet_track_checked(download_id, now=None, lane=None, check=False, pending=None, service=None):
    """(result, saved). Count one Usenet upgrade against the weekly quota and add it to the lane, once per nzo id,
    as one locked read-modify-write. With check=True it counts only while the quota has room and `lane` (the lane
    count read just before, None = unreadable, which keeps) is under the cap; otherwise the result is 'noroom' and
    `pending` (a dict), when given, is saved as this job's usenet_pending_drop entry in the same write. A job that
    is counted or has a pending drop is 'dup'. Raises UpgradeStateUnreadable (nothing written)."""
    now = now or _usenet_now()
    result = []

    def track(state):
        counted = state.get('usenet_counted') or {}
        if download_id in counted or download_id in (state.get('usenet_pending_drop') or {}):
            result.append('dup')
            return
        quota = weekly_quota_state(state, now)
        if check and (WEEKLY_UPGRADE_QUOTA - quota.get('count', 0) <= 0
                      or (lane is not None and UPGRADE_LANE_MAX > 0 and lane >= UPGRADE_LANE_MAX)):
            result.append('noroom')
            if pending is not None:
                cur = dict(state.get('usenet_pending_drop') or {})
                cur[download_id] = pending
                state['usenet_pending_drop'] = cur
            return
        cutoff = (now - timedelta(days=USENET_COUNTED_KEEP_DAYS)).isoformat()
        counted = {h: t for h, t in counted.items() if str(t) >= cutoff}
        counted[download_id] = now.isoformat()
        state['quota'] = {'count': quota.get('count', 0) + 1, 'week_start': quota['week_start']}
        state['usenet_counted'] = counted
        src = {h: s for h, s in (state.get('usenet_counted_src') or {}).items() if h in counted}
        if service:
            src[download_id] = service
        state['usenet_counted_src'] = src
        cur = dict(state.get('usenet_lane') or {})
        cur[download_id] = now.isoformat()
        state['usenet_lane'] = cur
        result.append('tracked')

    _, saved = _update_upgrade_state_checked(track)
    return result[0], saved


def _usenet_track(download_id, now=None, lane=None, check=False, service=None):
    """_usenet_track_checked without the pending entry: 'dup', 'noroom', 'tracked', or 'unsaved' (it would have
    been tracked but the state file could not be written, so nothing counts it)."""
    res, saved = _usenet_track_checked(download_id, now=now, lane=lane, check=check, service=service)
    return 'unsaved' if res == 'tracked' and not saved else res


def _arr_queue_record_id(source, download_id):
    """The *arr's queue id for a download id (case-insensitive), or None when it is not listed (or unreadable).
    Reads every page of the queue (a long queue no longer hides the record), including the records of a series or
    movie the *arr no longer has (deleted after the grab; the default queue view hides them)."""
    url, key = (SONARR_URL, SONARR_API_KEY) if source == 'Sonarr' else (RADARR_URL, RADARR_API_KEY)
    if not key:
        return None
    size = 500
    unknown = 'includeUnknownSeriesItems' if source == 'Sonarr' else 'includeUnknownMovieItems'
    try:
        for page in range(1, 41):
            r = requests.get(f'{url}/api/v3/queue', headers={'X-Api-Key': key},
                             params={'page': page, 'pageSize': size, unknown: True}, timeout=15)
            r.raise_for_status()
            doc = r.json() or {}
            recs = doc.get('records') or []
            for rec in recs:
                if str(rec.get('downloadId') or '').lower() == download_id and rec.get('id') is not None:
                    return rec['id']
            total = doc.get('totalRecords')
            if len(recs) < size or not isinstance(total, int) or page * size >= total:
                break
    except Exception as e:  # noqa: BLE001
        log.warning(f'{source}: queue read for {download_id} failed: {type(e).__name__}')
    return None


def _arr_queue_drop(source, download_id, remove_from_client, tries=None, blocklist=False):
    """Delete a grab's *arr queue record, with no new search (skipRedownload=true). By default never blocklisted, so
    a later pass may grab it again; blocklist=True keeps the *arr from grabbing that release again (a later search or
    RSS sync picks another). The record can appear a few seconds after the webhook: wait for it like the grab-time
    dedupe (`tries` queue reads, default GRAB_DEDUPE_TRIES; an hourly retry reads once). remove_from_client=True
    also has the *arr delete the download (a SABnzbd queue delete with its files, which leaves no history entry).
    True when deleted; False when the record never resolved or the delete failed (the caller fails closed:
    nothing is deleted blind)."""
    qid = None
    tries = GRAB_DEDUPE_TRIES if tries is None else max(1, tries)
    for attempt in range(1, tries + 1):
        qid = _arr_queue_record_id(source, download_id)
        if qid is not None:
            break
        if attempt < tries:
            time.sleep(GRAB_DEDUPE_DELAY)
    if qid is None:
        log.warning(f'{source}: no queue record for {download_id}; not removing it')
        return False
    url, key = (SONARR_URL, SONARR_API_KEY) if source == 'Sonarr' else (RADARR_URL, RADARR_API_KEY)
    try:
        r = requests.delete(f'{url}/api/v3/queue/{qid}', headers={'X-Api-Key': key},
                            params={'removeFromClient': bool(remove_from_client), 'blocklist': bool(blocklist),
                                    'skipRedownload': True},
                            timeout=15)
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        log.warning(f'{source}: removing {download_id} from the queue failed: {type(e).__name__}')
        return False
    return True


def _drop_usenet_grab(source, download_id, tries=None):
    """Remove a Usenet grab from the *arr's queue and SABnzbd (see _arr_queue_drop)."""
    return _arr_queue_drop(source, download_id, remove_from_client=True, tries=tries)


def _usenet_sab_delete(sab, source, download_id, what='Usenet upgrade'):
    try:
        sab.delete(download_id)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f'{source}: SABnzbd delete of {what} {download_id} failed: {type(e).__name__}')
        return False


def _usenet_drop_pending(sab, source, download_id, slot=None, tries=None, final=False):
    """Drop one Usenet upgrade whose pending-drop entry is already saved (or mirrored in memory). Pause it first
    when it is running. A job in the watch-hold category is deleted in SABnzbd directly (the *arr no longer lists
    it); otherwise the *arr removes it (_drop_usenet_grab, `tries` queue reads), and when that fails the job is
    read again: moved to watch-hold meanwhile -> deleted in SABnzbd; gone from a readable queue -> nothing left
    to drop. final=True (the *arr failed USENET_PENDING_ARR_TRIES hourly attempts, so it does not list the job):
    the *arr is not asked again; a job that is Paused in SABnzbd's queue now is deleted there directly (a queue
    delete leaves no history entry: nothing is marked failed or blocklisted), a running one is paused and deleted
    on the next pass. Returns 'dropped', 'gone' or 'pending' (still paused, still pending, never counted; retried
    later)."""
    if slot is None:
        status, slot, _ = _usenet_slot(sab, download_id)
        if status == 'gone':
            _usenet_pending_clear(download_id)
            return 'gone'
    if slot is not None and not _slot_paused(slot):
        _usenet_pause(sab, download_id)
    if slot is not None and slot.get('cat') == sab_hold.HOLD_LABEL:
        removed = _usenet_sab_delete(sab, source, download_id)
    elif final:
        removed = slot is not None and _slot_paused(slot) and _usenet_sab_delete(sab, source, download_id)
        if removed:
            log.info(f'{source}: the *arr does not list Usenet upgrade {download_id} after '
                     f'{USENET_PENDING_ARR_TRIES} hourly attempts; deleted in SABnzbd (no history entry, not '
                     f'blocklisted)')
    else:
        removed = _drop_usenet_grab(source, download_id, tries=tries)
        if not removed:
            status, again, _ = _usenet_slot(sab, download_id)
            if status == 'gone':
                _usenet_pending_clear(download_id)
                return 'gone'
            if status == 'ok' and again.get('cat') == sab_hold.HOLD_LABEL:
                removed = _usenet_sab_delete(sab, source, download_id)
            elif status == 'ok' and not _slot_paused(again):
                _usenet_pause(sab, download_id)
    if removed:
        _usenet_pending_clear(download_id)
        log.info(f'{source}: no room for Usenet upgrade {download_id} (lane or weekly quota); removed, not blocklisted')
        record_activity('cleanup', f'{source}: dropped a Usenet upgrade with no room in the lane or weekly quota')
        return 'dropped'
    log.warning(f'{source}: Usenet upgrade {download_id} not removed yet; it stays paused, is not counted and is retried')
    return 'pending'


def usenet_upgrade_gate(source, download_id, tries=None):
    """The grab-time gate for one Usenet upgrade. Returns 'off' (throttle not applicable), 'dup' (already counted
    or a drop is pending), 'gone' (SABnzbd answered and the job is not in its queue: nothing to throttle),
    'kept' (room: counted once, tracked, Low priority unless it is Paused), 'dropped' (no room: removed, not
    counted), 'pending' (no room, the drop did not go through yet: paused, not counted, retried) or 'failclosed'
    (an unexpected error: kept, counted where the state allows, Low if running).

    The decision (SABnzbd queue read, dup check, lane read from Deluge and SABnzbd, quota check, then track, or
    save the pending drop) runs under _upgrade_gate_lock, so concurrent grabs and the Deluge cap see each other's
    slots. The slow parts (the drop and its retries, SABnzbd writes) run after it. A state file that can't be
    saved is no room (the drop is then tracked in memory only), so a broken disk can't keep every upgrade.
    `tries`: queue reads for the drop's *arr record (default: the grab-time wait; the hourly re-decide reads once)."""
    sab = _usenet_throttle_sab()
    if sab is None:
        return 'off'
    decided = None
    try:
        with _upgrade_gate_lock:
            _usenet_deciding_touch(download_id)
            with _usenet_memo_lock:
                if download_id in _usenet_pending_mem:
                    return 'dup'
            status, slot, slots = _usenet_slot(sab, download_id)
            if status == 'gone':
                log.info(f'{source}: Usenet upgrade {download_id} is not in SABnzbd\'s queue; nothing to throttle')
                return 'gone'
            lane = upgrade_lane_count(sab_queue=slots) if UPGRADE_LANE_MAX > 0 else 0
            if lane is None:
                log.warning(f'{source}: upgrade lane unreadable; the lane does not limit Usenet upgrade {download_id}')
            pending = {'since': _usenet_now().isoformat(), 'source': source, 'paused_by_gate': False}
            service = 'sonarr' if source == 'Sonarr' else 'radarr'
            try:
                res, saved = _usenet_track_checked(download_id, lane=lane, check=True, pending=pending,
                                                   service=service)
            except UpgradeStateUnreadable:
                res, saved = 'noroom', False         # quota unknown: not admitted (logged by the reader)
            if res in ('tracked', 'noroom') and not saved:
                with _usenet_memo_lock:
                    _usenet_pending_mem[download_id] = pending
                res = 'unsaved'
            decided = res
        if decided == 'dup':
            return 'dup'
        if decided == 'tracked':
            if status != 'ok' or _slot_paused(slot):
                # Paused when decided: read again, now that it is tracked (a resume in between got no Low from
                # WatchIO.resume, which only knows lane members) (C)
                status, slot, _ = _usenet_slot(sab, download_id)
            if _usenet_set_low(sab, download_id, slot):
                log.info(f'{source}: Usenet upgrade {download_id} counted and set to Low priority')
            else:
                log.info(f'{source}: Usenet upgrade {download_id} counted; Low priority follows when it runs')
            return 'kept'
        if decided == 'unsaved' and _usenet_once_per('unsaved'):
            log.warning(f'{source}: upgrade state could not be saved; Usenet upgrade {download_id} is dropped, '
                        f'not kept (fail closed)')
        return _usenet_drop_pending(sab, source, download_id, slot if status == 'ok' else None, tries=tries)
    except Exception as e:  # noqa: BLE001
        log.error(f'{source}: Usenet upgrade gate failed for {download_id}: {type(e).__name__}')
        if decided is None:
            _usenet_gate_failed(sab, source, download_id)
        return 'failclosed'


def _usenet_gate_failed(sab, source, download_id):
    """The gate raised before deciding: keep the job the old fail-closed way (counted and in the lane, so a
    repeat webhook answers 'dup'; Low only if it is running). Each step on its own, never raises."""
    with _upgrade_gate_lock:
        try:
            _usenet_track(download_id, service='sonarr' if source == 'Sonarr' else 'radarr')
        except Exception as e:  # noqa: BLE001
            log.error(f'{source}: Usenet upgrade {download_id} could not be counted: {type(e).__name__}')
    try:
        _, slot, _ = _usenet_slot(sab, download_id)
        _usenet_set_low(sab, download_id, slot)
    except Exception as e:  # noqa: BLE001
        log.warning(f'{source}: Usenet upgrade {download_id}: Low priority not set: {type(e).__name__}')


def usenet_retry_pending_drops():
    """Hourly (priority_scheduler; first pass 5 minutes after start): retry the pending Usenet drops that no grab
    handler is deciding right now, oldest first, at most USENET_RETRY_ARR_MAX *arr attempts per pass (one queue
    read each); after USENET_PENDING_ARR_TRIES failed attempts a job still Paused in SABnzbd is deleted there
    directly (_usenet_drop_pending final). A job gone from SABnzbd's readable queue is cleared. An unreadable state
    file still retries the in-memory mirror (nothing is written then). A gate decision a restart interrupted
    (usenet_deciding in the state, no handler deciding it now) is run again first, with one queue read, and counts
    as one *arr attempt against the same per-pass cap. With the kill switch on
    (USENET_UPGRADE_THROTTLE=0) the pending drops are released instead: a job the gate paused is resumed only when
    SABnzbd shows it Paused and not in the watch-hold category; the watch hold takes the rest; an unreadable
    SABnzbd queue releases nothing this pass. Logs how many have been pending for over a day. Never raises."""
    sab = _watch_sab()
    if sab is None:
        return
    try:
        st = _load_upgrade_state()
        pending = dict(st.get('usenet_pending_drop') or {})
        interrupted = dict(st.get('usenet_deciding') or {})
    except UpgradeStateUnreadable:
        pending, interrupted = {}, {}
    with _usenet_memo_lock:
        for h, ent in _usenet_pending_mem.items():
            pending.setdefault(h, ent)
    # Re-decides first, oldest first: one queue read each (the record is listed by now or it is not), each counted
    # as one *arr attempt against USENET_RETRY_ARR_MAX; the rest wait for the next pass, their markers keeping the
    # watch hold off them meanwhile (R6X-3).
    arr_calls, waiting = 0, 0
    for h, ent in sorted(interrupted.items(), key=lambda kv: str((kv[1] or {}).get('since') or '')):
        if usenet_deciding(h):
            continue
        if arr_calls >= USENET_RETRY_ARR_MAX:
            waiting += 1
            continue
        arr_calls += 1
        _usenet_deciding_enter(h)
        try:
            res = usenet_upgrade_gate((ent or {}).get('source') or 'Radarr', h, tries=1)
            log.info(f'Usenet upgrade {h}: gate decision interrupted by a restart, decided again: {res}')
        except Exception as e:  # noqa: BLE001
            log.warning(f'Usenet upgrade {h}: re-deciding an interrupted gate failed: {type(e).__name__}')
        finally:
            _usenet_deciding_mark(h, None, False)
            _usenet_deciding_exit(h)
    if waiting:
        log.info(f'{waiting} interrupted Usenet upgrade decision(s) wait for the next pass ({USENET_RETRY_ARR_MAX} '
                 f'*arr attempts per pass)')
        waiting = 0
    if not pending:
        return
    if not _usenet_throttle_on():
        try:
            by_id = {str(x.get('nzo_id') or '').lower(): x for x in sab.queue() or []}
        except Exception as e:  # noqa: BLE001
            log.warning(f'Usenet upgrade throttle off: SABnzbd queue unreadable ({type(e).__name__}); pending '
                        f'drops released next pass')
            return
        for h, ent in pending.items():
            slot = by_id.get(h)
            if ((ent or {}).get('paused_by_gate') and slot is not None and _slot_paused(slot)
                    and slot.get('cat') != sab_hold.HOLD_LABEL):
                try:
                    sab.resume(h)
                except Exception as e:  # noqa: BLE001
                    log.warning(f'Usenet upgrade {h}: resume on release failed: {type(e).__name__}')
        with _usenet_memo_lock:
            for h in pending:
                _usenet_pending_mem.pop(h, None)

        def release(cur_st):
            cur = dict(cur_st.get('usenet_pending_drop') or {})
            for h in pending:
                cur.pop(h, None)
            cur_st['usenet_pending_drop'] = cur
        try:
            _update_upgrade_state(release)
        except UpgradeStateUnreadable:
            pass
        log.info(f'Usenet upgrade throttle off: released {len(pending)} pending drop(s)')
        return
    old = 0
    now = _usenet_now()
    for h, ent in sorted(pending.items(), key=lambda kv: str((kv[1] or {}).get('since') or '')):
        if usenet_deciding(h):
            continue
        final = _usenet_pending_tries(ent) >= USENET_PENDING_ARR_TRIES
        if not final and arr_calls >= USENET_RETRY_ARR_MAX:
            waiting += 1
            continue
        try:
            if not final:
                arr_calls += 1
            res = _usenet_drop_pending(sab, (ent or {}).get('source') or 'Radarr', h, tries=1, final=final)
        except Exception as e:  # noqa: BLE001
            log.warning(f'Usenet upgrade {h}: pending drop retry failed: {type(e).__name__}')
            res = 'pending'
        if res == 'pending':
            if not final:
                _usenet_pending_bump(h)
            try:
                since = datetime.fromisoformat(str((ent or {}).get('since')))
                if (now - since).total_seconds() > USENET_PENDING_WARN_S:
                    old += 1
            except (TypeError, ValueError):
                old += 1
    if waiting:
        log.info(f'{waiting} pending Usenet upgrade drop(s) wait for the next pass ({USENET_RETRY_ARR_MAX} *arr '
                 f'attempts per pass)')
    if old:
        log.warning(f'{old} Usenet upgrade drop(s) pending for over a day (paused, not counted)')


def handle_usenet_grab(data, source, download_id):
    """A Grab whose download id is a SABnzbd job. Not an upgrade (a new or missing release, including a pack with
    any missing episode): left alone, as on Deluge, unless every item it covers is offloaded
    (drop_offloaded_regrab, its own switch OFFLOAD_REGRAB_GUARD), or every missing episode it covers is offloaded
    and the rest have files (then it is an upgrade: it brings nothing genuinely missing). An upgrade the Deluge
    rules would also throttle (known size under 10GB is not) goes through the gate. Only the gate section is marked
    as in progress (usenet_deciding, in memory and in the state), with the throttle on, so the watch hold leaves
    the job alone while the gate decides it; a missing or new release never waits on it. The marker is written
    after the upgrade check, the offload check and the size rule (R6X-4: kept there, since marking earlier would
    mark new and missing releases too). A restart before it is written leaves that grab ungated (one uncounted
    upgrade per grab in flight); the window spans those checks: seconds for a single item, up to minutes for a
    large pack (one episode lookup each) or an offloaded-missing pack (up to OFFLOAD_PARSE_MAX parse calls)."""
    upgrade = is_upgrade_sonarr(data) if source == 'Sonarr' else is_upgrade_radarr(data)
    if not upgrade:
        offload = drop_offloaded_regrab(data, source, download_id)
        if offload is True:
            return
        if offload != 'upgrade':
            log.info(f'{source}: Usenet grab {download_id} is a new release, not throttling')
            return
    release = data.get('release') or {}
    title = release.get('releaseTitle') or ''
    raw = release.get('size')
    known = isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0
    facts = {'title': title, 'size_gb': round(raw / (1024 ** 3), 2) if known else None,
             'quality': str(release.get('quality') or '') or None, 'codec': _llm_tags(title)['codec']}
    if _hevc_shrink_veto(source, data, download_id, facts, torrent=False)[0]:
        return
    if _usenet_throttle_sab() is None:
        log.info(f'{source}: Usenet upgrade {download_id}, upgrade throttle off')
        return
    raw_size = (data.get('release') or {}).get('size')
    # Same rule as Deluge: a known size under 10GB runs unthrottled; unknown (0, missing) is throttled.
    if isinstance(raw_size, (int, float)) and not isinstance(raw_size, bool) and 0 < raw_size < 10 * 1024 ** 3:
        log.info(f'{source}: Usenet upgrade {download_id} is under 10GB, not throttling')
        return
    _usenet_deciding_enter(download_id)
    try:
        _usenet_deciding_mark(download_id, source, True)
        usenet_upgrade_gate(source, download_id)
    finally:
        _usenet_deciding_mark(download_id, source, False)
        _usenet_deciding_exit(download_id)


# ── Offloaded items are never downloaded again ───────────────────────────────
# The tiering offload swaps a library file for a symlink into tierfs. If tierfs is down, or the arr rescans while
# the link dangles, the arr sees the item as missing, and a backfill pass or an RSS grab would fetch it again.
# So a non-upgrade grab whose target is offloaded is dropped (through the *arr queue first; when that fails, in the
# download client directly, never blocklisted), and the backfill passes skip what is offloaded. OFFLOAD_REGRAB_GUARD=0 turns both off; the
# USENET_UPGRADE_THROTTLE kill switch does not (it covers the Usenet upgrade throttle only).
# Only the links are listed (lstat), never followed: a hung tierfs cannot block a webhook thread here.
# Any offload link counts, live or dangling. A link whose tierfs target is really lost keeps its item "offloaded"
# here (grabs dropped, backfill skips it); the recovery path is the tiering redownload (redownload.py), which
# removes the link first.

OFFLOAD_VIDEO_EXTS = tuple(watch_hold.VIDEO_EXTS) + ('.m2ts', '.webm', '.mpg', '.mpeg', '.vob', '.flv')
OFFLOAD_PARSE_MAX = 100     # Sonarr parse calls per check for link names the local matcher cannot read
OFFLOAD_PARSE_NEG_TTL_S = 86400   # a link Sonarr has no record of is looked up again after a day
OFFLOAD_PARSE_CACHE_MAX = 4096
# (series id, link path in the series folder) -> (frozenset of (season, episode), monotonic time stored); an empty
# set: Sonarr has no record of the link (kept OFFLOAD_PARSE_NEG_TTL_S). Oldest entry evicted when full.
_offload_parse_cache = {}
_offload_unknown = [0]      # grabs left alone (offload state unknown) since the last rate-limited warning


def _offload_guard_on():
    """OFFLOAD_REGRAB_GUARD is not 0 (read on every call; default on)."""
    return os.environ.get('OFFLOAD_REGRAB_GUARD', '1').strip().lower() not in ('0', 'false', 'off', 'no')


def _offload_links(arr_path):
    """Sorted paths (relative to the item's library folder, an *arr '/data/...' path) of the video symlinks under
    it. Listed with scandir and lstat only; no link is followed. [] when the folder does not exist but its parent
    (the root folder) does: nothing offloaded. None when unknown: not a '/data' path, the data root or the root
    folder missing (a share that is not mounted), or a read error."""
    local = _relink_path(arr_path)
    if not local or not os.path.isdir(RELINK_DATA_ROOT):
        return None
    out, stack = [], ['']
    try:
        if not os.path.lexists(local):
            return [] if os.path.isdir(os.path.dirname(local)) else None
        while stack:
            rel = stack.pop()
            with os.scandir(os.path.join(local, rel) if rel else local) as it:
                for entry in it:
                    sub = f'{rel}/{entry.name}' if rel else entry.name
                    if entry.is_symlink():
                        if os.path.splitext(entry.name)[1].lower() in OFFLOAD_VIDEO_EXTS:
                            out.append(sub)
                    elif entry.is_dir(follow_symlinks=False):
                        stack.append(sub)
    except OSError:
        return None
    return sorted(out)


# One S/E token: season, first episode, then any continuations: "E02" (a listed episode) or "-E02" / "-02" (a
# hyphen: an inclusive range up to that episode). Up to 4 digits each and never followed by another digit, so
# E100 is not E10 and E1080p is not an episode.
_EP_TOKEN = re.compile(r'(?i)(?<![a-z0-9])s(\d{1,4})[ ._-]?e(\d{1,4})(?!\d)((?:-?e\d{1,4}(?!\d)|-\d{1,4}(?!\d))*)')
_EP_MORE = re.compile(r'(?i)(-?)e?(\d{1,4})')
_EP_GAP = re.compile(r'[\s._-]*')    # what may stand between two tokens of one run: separators only
EPISODE_SPAN_MAX = 50       # a hyphen span wider than this is not a range (a resolution, a year): ignored


def _name_episodes(name):
    """The (season, episode) pairs a file name carries, for every Sonarr multi-episode style: Range S01E01-03,
    Prefixed Range S01E01-E03, Extend S01E01-02-03, Scene S01E01-E02-E03 (a hyphen is an inclusive range from the
    previous number), Repeat S01E01E02E03 (each listed), Duplicate S01E01.S01E02 / S01E01 - S01E02 (tokens with
    only separators between them). Only that first run of tokens counts: Sonarr names put the episodes before the
    episode title, so a token inside the title ('S01E01 - The S02E03 Story') is not an episode. Specials are
    season 0. Exact numbers, leading zeros optional. A hyphen to a number not above the previous one, or more than
    EPISODE_SPAN_MAX above it, adds nothing. Names this cannot read (1x01, daily, absolute) give an empty set."""
    out = set()
    name = name or ''
    end = None
    for m in _EP_TOKEN.finditer(name):
        if end is not None and not _EP_GAP.fullmatch(name[end:m.start()]):
            break
        end = m.end()
        season, prev = int(m.group(1)), int(m.group(2))
        out.add((season, prev))
        for hyphen, num in _EP_MORE.findall(m.group(3)):
            n = int(num)
            if not hyphen:
                out.add((season, n))
                prev = n
            elif prev < n <= prev + EPISODE_SPAN_MAX:
                out.update((season, k) for k in range(prev + 1, n + 1))
                prev = n
    return out


_SEASON_DIR = re.compile(r'(?i)^season[ ._-]*(\d{1,4})$')


def _link_folder_season(rel):
    """The season a link's folder names ('Season 3' -> 3, 'Specials' -> 0), or None (no season folder)."""
    parts = rel.split('/')
    if len(parts) < 2:
        return None
    folder = parts[-2].strip()
    if folder.lower() == 'specials':
        return 0
    m = _SEASON_DIR.match(folder)
    return int(m.group(1)) if m else None


def _offload_cache_get(key):
    """The cached pairs for an offload link (an empty frozenset: no Sonarr record), or None (not cached, or a
    no-record entry older than OFFLOAD_PARSE_NEG_TTL_S)."""
    with _usenet_memo_lock:
        hit = _offload_parse_cache.get(key)
        if hit is None:
            return None
        pairs, at = hit
        if not pairs and time.monotonic() - at > OFFLOAD_PARSE_NEG_TTL_S:
            _offload_parse_cache.pop(key, None)
            return None
        return pairs


def _offload_cache_put(key, pairs):
    with _usenet_memo_lock:
        _offload_parse_cache.pop(key, None)
        while len(_offload_parse_cache) >= OFFLOAD_PARSE_CACHE_MAX:
            _offload_parse_cache.pop(next(iter(_offload_parse_cache)))
        _offload_parse_cache[key] = (frozenset(pairs), time.monotonic())


def _sonarr_parse_link(series_id, series_path, rel):
    """The (season, episode) pairs Sonarr's own parser maps an offload link to, for the names the local matcher
    cannot read (1x01, daily air dates, absolute numbers, no separator before S01E01): GET /api/v3/parse with the
    file's *arr path (Sonarr parses the path and maps it to its series and episodes). A non-empty frozenset when
    Sonarr maps it to this series with at least one episode; an empty one when Sonarr answered but did not (another
    series, no episode); None when it could not be asked (error). Logs the exception type only."""
    if not series_id or not series_path:
        return None
    try:
        r = requests.get(f'{SONARR_URL}/api/v3/parse', headers={'X-Api-Key': SONARR_API_KEY},
                         params={'title': rel.rsplit('/', 1)[-1], 'path': f'{series_path.rstrip("/")}/{rel}'},
                         timeout=15)
        r.raise_for_status()
        body = r.json() or {}
    except Exception as e:  # noqa: BLE001
        log.warning(f'Sonarr parse of an offload link failed: {type(e).__name__}')
        return None
    if not isinstance(body, dict):
        return None
    if (body.get('series') or {}).get('id') != series_id:
        return frozenset()
    return frozenset((e.get('seasonNumber'), e.get('episodeNumber')) for e in body.get('episodes') or []
                     if isinstance(e, dict) and isinstance(e.get('seasonNumber'), int)
                     and isinstance(e.get('episodeNumber'), int))


def _sonarr_link_records(series_id, series_path, episodes=None):
    """{path in the series folder: frozenset of (season, episode)} from Sonarr's own records of a series: its
    tracked episode files (relativePath; the episodes whose episodeFileId is that file) and its EpisodeFileDeleted
    history (eventType 5: one row per episode, sourceTitle the deleted file's full *arr path; written when a file
    goes missing from disk or is upgraded). `episodes`: the series' episode list when the caller has it (read
    here otherwise). None when any of them can't be read. Logs the exception type only."""
    if not series_id or not series_path:
        return None
    hdr = {'X-Api-Key': SONARR_API_KEY}
    try:
        if episodes is None:
            r = requests.get(f'{SONARR_URL}/api/v3/episode', headers=hdr, params={'seriesId': series_id},
                             timeout=30)
            r.raise_for_status()
            episodes = r.json()
        r = requests.get(f'{SONARR_URL}/api/v3/episodefile', headers=hdr, params={'seriesId': series_id},
                         timeout=30)
        r.raise_for_status()
        files = r.json()
        r = requests.get(f'{SONARR_URL}/api/v3/history/series', headers=hdr,
                         params={'seriesId': series_id, 'eventType': 5}, timeout=30)
        r.raise_for_status()
        history = r.json()
    except Exception as e:  # noqa: BLE001
        log.warning(f'Sonarr records for offload links unreadable: {type(e).__name__}')
        return None
    if not all(isinstance(x, list) for x in (episodes, files, history)):
        return None
    by_id, by_file = {}, {}
    for e in episodes:
        if not isinstance(e, dict):
            continue
        pair = (e.get('seasonNumber'), e.get('episodeNumber'))
        if not (isinstance(pair[0], int) and isinstance(pair[1], int)):
            continue
        if e.get('id') is not None:
            by_id[e['id']] = pair
        if e.get('episodeFileId'):
            by_file.setdefault(e['episodeFileId'], set()).add(pair)
    out = {}
    for f in files:
        if isinstance(f, dict) and isinstance(f.get('relativePath'), str) and f.get('id') in by_file:
            out.setdefault(f['relativePath'].lstrip('/'), set()).update(by_file[f['id']])
    base = series_path.rstrip('/') + '/'
    for row in history:
        if not isinstance(row, dict) or row.get('eventType') not in (5, 'episodeFileDeleted'):
            continue
        src = row.get('sourceTitle')
        if isinstance(src, str) and src.startswith(base) and row.get('episodeId') in by_id:
            out.setdefault(src[len(base):], set()).add(by_id[row['episodeId']])
    return {k: frozenset(v) for k, v in out.items()}


def _offload_link_episodes(links, series_id, series_path, seasons=None, episodes=None):
    """(pairs, unknown, norecord) for a series' offload links. `pairs`: the (season, episode) pairs they carry.
    A link name the local matcher cannot read is looked up in Sonarr's own records of the series (tracked files,
    EpisodeFileDeleted history: _sonarr_link_records, read once, only when such a link is not cached), then in
    Sonarr's parser (at most OFFLOAD_PARSE_MAX calls). A link Sonarr has no record of in any of them, all read, is
    not a file Sonarr ever had, so not an offloaded episode: it covers nothing and is counted in `norecord` (cached
    for OFFLOAD_PARSE_NEG_TTL_S). `unknown`: the folder season of every link still unresolved after a failed read
    or past the parse cap (None for a link outside a season folder: it could be any season). Only the links that
    could matter are looked up: those whose folder season is in `seasons` (None: all) or unknown. `episodes`: the
    series' episode list when the caller has it."""
    pairs, unknown, norecord, todo = set(), set(), 0, []
    for rel in links:
        got = _name_episodes(rel.rsplit('/', 1)[-1])
        if got:
            pairs |= got
            continue
        folder = _link_folder_season(rel)
        if seasons is not None and folder is not None and folder not in seasons:
            continue
        got = _offload_cache_get((series_id, rel)) if series_id else None
        if got is None:
            todo.append((rel, folder))
        elif got:
            pairs |= got
        else:
            norecord += 1
    if not todo:
        return pairs, unknown, norecord
    records, calls = _sonarr_link_records(series_id, series_path, episodes), 0
    for rel, folder in todo:
        got = None if records is None else records.get(rel)
        if got is None and calls < OFFLOAD_PARSE_MAX:
            calls += 1
            got = _sonarr_parse_link(series_id, series_path, rel)
            if got is not None and not got and records is None:
                got = None   # Sonarr's records unread: an unmapped parse answer is not "no record"
        if got is None:
            unknown.add(folder)
            continue
        _offload_cache_put((series_id, rel), got)
        if got:
            pairs |= got
        else:
            norecord += 1
    return pairs, unknown, norecord


def _maybe_linked(unknown, season):
    """An unread link could cover an episode of `season`."""
    return None in unknown or season in unknown


def _sonarr_has_file(series_id):
    """{(season, episode): hasFile} for a series, or None when Sonarr can't be read. Logs the type only."""
    try:
        r = requests.get(f'{SONARR_URL}/api/v3/episode', headers={'X-Api-Key': SONARR_API_KEY},
                         params={'seriesId': series_id}, timeout=15)
        r.raise_for_status()
        body = r.json()
    except Exception as e:  # noqa: BLE001
        log.warning(f'Sonarr episode list unreadable for the offload check: {type(e).__name__}')
        return None
    if not isinstance(body, list):
        return None
    return {(e.get('seasonNumber'), e.get('episodeNumber')): bool(e.get('hasFile')) for e in body
            if isinstance(e, dict) and isinstance(e.get('seasonNumber'), int)
            and isinstance(e.get('episodeNumber'), int)}


def grab_target_offloaded(data, source):
    """True when the item a non-upgrade grab targets is offloaded, False when it is not, None when unknown,
    'upgrade' (Sonarr) when every MISSING episode it covers is offloaded and the others have files.
    Sonarr: True only when EVERY episode the grab covers has an offload link (a pack with a missing episode must
    go through). When some but not all of them have one, the series' episode list is read once: if every episode
    without a link has a file, the grab brings nothing genuinely missing and is an upgrade ('upgrade': the caller
    sends it down the upgrade path: counted, quota, lane, throttled; never dropped). A missing episode without a
    link keeps it a new grab (owner rule: missing is never held back); so does an unreadable episode list. A link
    name the local matcher cannot read goes to Sonarr's records and parser (_offload_link_episodes); a link still
    unread in a season a missing episode needs makes it None (unknown: the grab is left alone), never silently
    "not offloaded". Radarr: any video symlink in the movie folder. Any link counts, live or dangling (see the
    section comment)."""
    if source == 'Sonarr':
        series = data.get('series') or {}
        path = series.get('path')
        eps = [(e.get('seasonNumber'), e.get('episodeNumber')) for e in data.get('episodes') or []]
        eps = {(s, n) for s, n in eps if isinstance(s, int) and isinstance(n, int)}
        if not path or not eps:
            return None
    else:
        movie = data.get('movie') or {}
        path = movie.get('folderPath') or movie.get('path')
        if not path:
            return None
    links = _offload_links(path)
    if links is None:
        return None
    if source != 'Sonarr':
        return bool(links)
    if not links:
        return False
    pairs, unknown, _ = _offload_link_episodes(links, series.get('id'), path, {s for s, _ in eps})
    left = eps - pairs
    if not left:
        return True
    if eps & pairs and series.get('id'):
        has = _sonarr_has_file(series.get('id'))
        if has and all(has.get(p) is True for p in left):
            return 'upgrade'
        if has is not None:
            left = {p for p in left if not has.get(p)}
    if any(_maybe_linked(unknown, s) for s, _ in left):
        return None
    return False


def _offload_unknown_note(source, download_id):
    """An offload check that could not decide: info with the id every time; a warning and an activity row with
    the count at most once an hour (a backfill can bring hundreds of grabs)."""
    log.info(f'{source}: offload state of grab {download_id} unknown; grab left alone')
    with _usenet_memo_lock:
        _offload_unknown[0] += 1
    if _usenet_once_per('offload-unknown'):
        with _usenet_memo_lock:
            n, _offload_unknown[0] = _offload_unknown[0], 0
        log.warning(f'offload check: {n} grab(s) left alone since the last warning because their offload state '
                    f'was unknown (library folder, its root folder or a link name unreadable)')
        record_activity('cleanup', f'offload check unknown for {n} grab(s); grabs left alone')


def _deluge_is_finished(torrent_hash):
    """Deluge's is_finished for one torrent (True, False or None when it has no answer). Raises when Deluge can't
    be read."""
    resp = session.post(f'{DELUGE_URL}/json',
                        json={'method': 'core.get_torrent_status', 'params': [torrent_hash, ['is_finished']],
                              'id': 66}, timeout=10)
    resp.raise_for_status()
    return (resp.json().get('result') or {}).get('is_finished')


def _pause_unfinished_torrent(torrent_hash):
    """Pause a torrent Deluge reports as not finished (still downloading). True when paused; False when it is
    finished (left seeding); None when Deluge has no status for it (gone or unreadable). One that finishes between the read and the pause is resumed, so it keeps seeding
    (R6X-5); when that second read fails it stays paused. Raises when Deluge can't be read first."""
    fin = _deluge_is_finished(torrent_hash)
    if fin is not False:
        return None if fin is None else False
    deluge_pause_torrent(torrent_hash)
    try:
        if _deluge_is_finished(torrent_hash) is True:
            deluge_resume_torrent(torrent_hash)
            return False
    except Exception as e:  # noqa: BLE001
        log.warning(f'{torrent_hash}: re-read after the pause failed ({type(e).__name__}); left paused')
    return True


def _offload_usenet_client_drop(source, download_id):
    """The *arr did not remove an offloaded Usenet re-grab: delete the job in SABnzbd (a queue delete leaves no
    history entry, so nothing is marked failed or blocklisted; the *arr drops a tracked download that vanishes from
    its client without a failed event). When that fails too, pause it if SABnzbd answers; the activity row carries
    the nzo id for a manual removal, and the watch hold leaves it alone until a restart (_offload_hold_mem, memory
    only). Never raises."""
    sab = _watch_sab()
    if sab is not None and _usenet_sab_delete(sab, source, download_id, what='re-grab'):
        log.info(f'{source}: grab {download_id} targets an offloaded item; the *arr did not remove it, deleted in '
                 f'SABnzbd (no history entry, not blocklisted)')
        record_activity('cleanup', f'{source}: dropped re-grab {download_id} of an offloaded item in SABnzbd')
        return
    paused = False
    if sab is not None and _usenet_slot(sab, download_id.lower())[0] == 'gone':
        log.info(f'{source}: grab {download_id} targets an offloaded item; already gone from SABnzbd (the *arr delete '
                 f'went through)')
        record_activity('cleanup', f'{source}: dropped re-grab {download_id} of an offloaded item')
        return
    with _usenet_memo_lock:
        _offload_hold_mem.add(download_id.lower())
    if sab is not None:
        try:
            sab.pause(download_id)
            paused = True
        except Exception as e:  # noqa: BLE001
            log.warning(f'{source}: SABnzbd pause of re-grab {download_id} failed: {type(e).__name__}')
    state = 'paused in SABnzbd' if paused else 'not paused'
    log.warning(f'{source}: re-grab {download_id} of an offloaded item not removed by the *arr or SABnzbd; {state}')
    record_activity('cleanup', f'{source}: re-grab {download_id} of an offloaded item not removed ({state}); '
                               f'remove it by hand')


def _offload_deluge_client_drop(source, download_id, arr_dropped):
    """Deluge's copy of an offloaded re-grab, after the *arr drop (arr_dropped) or after it failed: remove_torrent
    with its guards (a partial that never finished is removed even when it uploaded some bytes while the
    *arr was asked (the never_finished_ok opt-in); when the *arr still tracks it, it drops the vanished download without a
    failed event). A guard keeps it (keep label, the seed floor for a torrent that finished, active seeding): an
    unfinished one is paused, a finished one keeps seeding. Deluge failing: an
    unfinished one is paused if Deluge answers that (R6C-4). The activity row always carries the hash. Never
    raises."""
    h = download_id.lower()
    tracked = 'the arr no longer tracks it' if arr_dropped else 'the arr queue drop failed'
    try:
        deluge_login()
        if remove_torrent(h, remove_data=True, quiet_names=True, never_finished_ok=True) != DEFERRED:
            log.info(f'{source}: grab {download_id} targets an offloaded item; removed, not blocklisted'
                     + ('' if arr_dropped else ' (removed in Deluge; the arr queue drop failed)'))
            record_activity('cleanup', f'{source}: dropped re-grab {download_id} of an offloaded item')
        elif (paused := _pause_unfinished_torrent(h)):
            log.warning(f'{source}: re-grab {download_id} of an offloaded item: {tracked}; '
                        f'Deluge removal deferred by its guards, paused there')
            record_activity('cleanup', f'{source}: re-grab {download_id} of an offloaded item, {tracked}, '
                                       f'paused in Deluge (removal deferred)')
        elif paused is None:
            log.warning(f'{source}: re-grab {download_id} of an offloaded item: {tracked}; '
                        f'not found in Deluge (gone or unreadable)')
            record_activity('cleanup', f'{source}: re-grab {download_id} of an offloaded item, {tracked}, '
                                       f'not found in Deluge (gone or unreadable)')
        else:
            log.warning(f'{source}: re-grab {download_id} of an offloaded item: {tracked}; '
                        f'finished in Deluge, kept seeding by its removal guards')
            record_activity('cleanup', f'{source}: re-grab {download_id} of an offloaded item, {tracked}, '
                                       f'kept seeding in Deluge')
        return
    except Exception as e:  # noqa: BLE001
        log.warning(f'{source}: Deluge removal of re-grab {download_id} failed ({type(e).__name__}); {tracked}')
    try:
        state = 'paused in Deluge' if _pause_unfinished_torrent(h) else 'not paused: finished or gone'
    except Exception as e:  # noqa: BLE001
        log.warning(f'{source}: Deluge pause of re-grab {download_id} failed: {type(e).__name__}')
        state = 'not paused'
    record_activity('cleanup', f'{source}: re-grab {download_id} of an offloaded item, {tracked}, Deluge removal '
                               f'failed ({state}); remove it by hand')


def drop_offloaded_regrab(data, source, download_id):
    """Drop a non-upgrade grab of an offloaded item (never blocklisted). True when every item it targets is
    offloaded: the grab is handled here and the caller does nothing more with it (never "new release", never
    queue_top, never resumed by a deciding exit), whether or not every removal step went through. 'upgrade' when
    every missing episode it covers is offloaded (grab_target_offloaded: the caller handles it as an upgrade);
    False otherwise. An unknown target (counted, see _offload_unknown_note) is left alone.
    A Usenet job: the *arr deletes the record and the job (a fresh SABnzbd job, nothing seeded); when it does not
    (record not listed in time, queue read or delete failed) the job is deleted in SABnzbd directly
    (_offload_usenet_client_drop). The watch hold leaves the job alone until the last step ran (usenet_deciding, in
    memory only: nothing is persisted for an offload drop). A torrent: the *arr deletes only the record
    (removeFromClient=false), then, whether or not that went through, the torrent goes through remove_torrent with
    all its guards (_offload_deluge_client_drop). When everything fails the download is paused where the client
    answers and the activity row carries its id for a manual removal. Off with OFFLOAD_REGRAB_GUARD=0. Logs and
    activity carry the download id only. Never raises."""
    if not _offload_guard_on():
        return False
    offloaded = None
    try:
        offloaded = grab_target_offloaded(data, source)
        if offloaded is None:
            _offload_unknown_note(source, download_id)
            return False
        if offloaded == 'upgrade':
            log.info(f'{source}: grab {download_id}: every missing episode it covers is offloaded; handled as an '
                     f'upgrade')
            return 'upgrade'
        if offloaded is not True:
            return False
        if sab_hold.is_usenet_id(download_id):
            _usenet_deciding_enter(download_id)
            try:
                if _drop_usenet_grab(source, download_id):
                    log.info(f'{source}: grab {download_id} targets an offloaded item; removed, not blocklisted')
                    record_activity('cleanup', f'{source}: dropped re-grab {download_id} of an offloaded item')
                else:
                    _offload_usenet_client_drop(source, download_id)
            finally:
                _usenet_deciding_exit(download_id)
            return True
        arr_dropped = _arr_queue_drop(source, download_id, remove_from_client=False)
        _offload_deluge_client_drop(source, download_id, arr_dropped)
        return True
    except Exception as e:  # noqa: BLE001
        log.error(f'{source}: offload check failed for {download_id}: {type(e).__name__}')
    return offloaded is True


def _real_library_file(arr_path):
    """True when an *arr file path is a regular file in the library here (exists, not an offload symlink)."""
    local = _relink_path(arr_path) if arr_path else None
    return bool(local) and os.path.lexists(local) and not os.path.islink(local)


def _sonarr_files_below_cutoff(series_id):
    """{episode file id: file} for this series' files below cutoff: Sonarr's qualityCutoffNotMet, or a custom
    format score under the quality profile's cutoffFormatScore when the profile allows upgrades (Sonarr v4
    upgrades on either). The series and profile are read only when the files carry a score. Raises when Sonarr
    can't be read."""
    hdr = {'X-Api-Key': SONARR_API_KEY}
    r = requests.get(f'{SONARR_URL}/api/v3/episodefile', headers=hdr, params={'seriesId': series_id}, timeout=30)
    r.raise_for_status()
    files = [f for f in (r.json() or []) if isinstance(f, dict) and f.get('id') is not None]
    floor = None
    if any(isinstance(f.get('customFormatScore'), int) for f in files):
        s = requests.get(f'{SONARR_URL}/api/v3/series/{series_id}', headers=hdr, timeout=15)
        s.raise_for_status()
        profile_id = (s.json() or {}).get('qualityProfileId')
        if profile_id:
            p = requests.get(f'{SONARR_URL}/api/v3/qualityprofile/{profile_id}', headers=hdr, timeout=15)
            p.raise_for_status()
            prof = p.json() or {}
            if prof.get('upgradeAllowed') and isinstance(prof.get('cutoffFormatScore'), int):
                floor = prof['cutoffFormatScore']
    return {f['id']: f for f in files
            if f.get('qualityCutoffNotMet')
            or (floor is not None and isinstance(f.get('customFormatScore'), int) and f['customFormatScore'] < floor)}


def _sonarr_episode_plan(series_id, links, series_path=None, missing_only=False):
    """The backfill plan for a series whose folder holds offload links. None when no monitored missing episode has
    a link or may have one (search the series as usual). Else a dict:
      'seasons'  : seasons searched whole (SeasonSearch: packs allowed, as SeriesSearch does per season): no linked
                   or uncertain missing episode in them, and something aired to search (a missing episode, or in an
                   upgrade pass a file below cutoff). In a missing-only pass a season with a file below cutoff is
                   searched per episode instead, so no upgrade is searched.
      'episodes' : episode ids searched one by one: in the seasons holding a linked or uncertain missing episode,
                   the aired missing episodes without a link (none of an uncertain season's), plus in an upgrade
                   pass the episodes below cutoff whose file is a real library file (not a link); and the aired
                   missing episodes of a missing-only season with a file below cutoff.
      'skipped'  : monitored missing episodes left out because an offload link for them is on disk;
      'uncertain': monitored missing episodes left out because a link in their season could not be resolved this
                   pass (a failed read or the parse cap; logged with the series id by the caller; never searched
                   blind);
      'norecord' : offload links Sonarr has no record of (not a tracked file, not a deleted one, not parsed to this
                   series): they cover no episode, so they hold nothing back.
    Unaired episodes (no airDateUtc, or later than now) are never searched, as in Sonarr's own missing search.
    Episode files are read only when the series has some. Raises when Sonarr can't be read."""
    r = requests.get(f'{SONARR_URL}/api/v3/episode', headers={'X-Api-Key': SONARR_API_KEY},
                     params={'seriesId': series_id}, timeout=30)
    r.raise_for_status()
    raw = r.json()
    episodes = [e for e in raw if isinstance(e, dict) and e.get('monitored')]
    missing = [e for e in episodes if not e.get('hasFile')]
    if not missing:
        return None
    pairs, unknown, norecord = _offload_link_episodes(links, series_id, series_path,
                                                      {e.get('seasonNumber') for e in missing}, raw)
    split, free, linked_n, uncertain_n = set(), [], 0, 0
    for e in missing:
        season = e.get('seasonNumber')
        if (season, e.get('episodeNumber')) in pairs:
            linked_n += 1
            split.add(season)
        elif _maybe_linked(unknown, season):
            uncertain_n += 1
            split.add(season)
        else:
            free.append(e)
    if not split:
        return None
    now = _usenet_now().strftime('%Y-%m-%dT%H:%M:%S')
    with_file = [e for e in episodes if e.get('hasFile') and e.get('episodeFileId') and e.get('id') is not None]
    below = _sonarr_files_below_cutoff(series_id) if with_file else {}
    seasons_below = {e.get('seasonNumber') for e in with_file if e['episodeFileId'] in below}
    search_eps, search_seasons = set(), set()
    for e in free:
        aired = e.get('airDateUtc')
        if e.get('id') is None or not (isinstance(aired, str) and aired[:19] < now):
            continue
        season = e.get('seasonNumber')
        if season in split or (missing_only and season in seasons_below):
            search_eps.add(e['id'])
        else:
            search_seasons.add(season)
    if not missing_only:
        for e in with_file:
            f = below.get(e['episodeFileId'])
            if f is None:
                continue
            if e.get('seasonNumber') not in split:
                search_seasons.add(e.get('seasonNumber'))
            elif _real_library_file(f.get('path')):
                search_eps.add(e['id'])
    return {'episodes': sorted(search_eps), 'seasons': sorted(s for s in search_seasons if isinstance(s, int)),
            'skipped': linked_n, 'uncertain': uncertain_n, 'norecord': norecord}


def skip_missing_offloads(kind, batch, paths, episode_plan=None, missing_only=False):
    """`batch` (after the refresh and rescan) without the items the arr now lists as MISSING that have an offload
    symlink on disk: the library file is offloaded, the arr just does not see it, and a search would download it
    again. Items whose offloaded files the arr still sees are kept. Only the links are listed, never followed (a
    hung tierfs cannot block this). An item whose offload state is unknown (its folder or root folder unreadable or
    missing, a non-'/data' path, the arr unreadable) is skipped and counted: fail closed. An item with no library
    path, or whose folder does not exist yet under a readable root folder, is kept. `paths` maps id -> *arr path.
    OFFLOAD_REGRAB_GUARD=0 returns `batch` unchanged. Logs counts only.

    Sonarr: a series is not skipped whole for one offloaded episode. With an `episode_plan` dict, such a series
    leaves the returned list and gets plan[series id] = _sonarr_episode_plan's dict (seasons searched whole,
    episode ids searched one by one; `missing_only` is passed through). Without a dict it is skipped whole, as
    for Radarr."""
    if not _offload_guard_on():
        return list(batch)
    kept, skipped, unknown = [], 0, 0
    split, eps_skipped, eps_uncertain, eps_searched, seasons_searched = 0, 0, 0, 0, 0
    uncertain_ids, norecord_ids = [], []
    for i in batch:
        path = paths.get(i)
        if not path:
            kept.append(i)
            continue
        try:
            links = _offload_links(path)
            if links is None:
                unknown += 1
                continue
            if not links:
                kept.append(i)
                continue
            if kind == 'Radarr':
                r = requests.get(f'{RADARR_URL}/api/v3/movie/{i}', headers={'X-Api-Key': RADARR_API_KEY}, timeout=15)
                r.raise_for_status()
                hit = not r.json().get('hasFile')
            else:
                plan = _sonarr_episode_plan(i, links, path, missing_only=missing_only)
                hit = plan is not None
                if hit and episode_plan is not None:
                    episode_plan[i] = plan
                    split += 1
                    eps_searched += len(plan['episodes'])
                    seasons_searched += len(plan['seasons'])
                    eps_skipped += plan['skipped']
                    eps_uncertain += plan['uncertain']
                    if plan['uncertain']:
                        uncertain_ids.append(i)
                    if plan.get('norecord'):
                        norecord_ids.append(i)
                    continue
        except Exception as e:  # noqa: BLE001
            log.warning(f'{kind} bulk search: offload check failed ({type(e).__name__}); skipping one item')
            unknown += 1
            continue
        if hit:
            skipped += 1
        else:
            kept.append(i)
    if unknown:
        log.warning(f'{kind} bulk search: skipped {unknown} of {len(batch)} item(s) whose offload state is unknown '
                    f'(library folder, its root folder or the arr unreadable)')
    if eps_uncertain:
        log.warning(f'{kind} bulk search: {eps_uncertain} missing episode(s) not searched this pass: an offload link '
                    f'in their season could not be resolved (series ids {sorted(uncertain_ids)[:20]})')
    if norecord_ids:
        log.info(f'{kind} bulk search: offload links with no Sonarr record (cover no episode) in series ids '
                 f'{sorted(norecord_ids)[:20]}')
    if split:
        log.info(f'{kind} bulk search: {split} series searched by plan: {seasons_searched} whole season(s), '
                 f'{eps_searched} episode(s) one by one, {eps_skipped} offloaded episode(s) left out')
        if eps_skipped:
            log.warning(f'{kind} bulk search: {eps_skipped} missing episode(s) in {split} series have an offload link '
                        f'on disk (tierfs reads are failing or the arr rescanned while they were); not searched')
    if skipped:
        log.warning(f'{kind} bulk search: skipped {skipped} of {len(batch)} item(s) the arr lists as missing but whose offload link is on disk')
    return kept


def _seed_retire_on():
    return SEED_RETIRE_DAYS > 0 or SEED_IDLE_DAYS > 0


def retire_old_seeds(dry_run=False):
    """Stop seeding finished torrents on a managed label in a healthy swarm
    (deluge_trim.seed_retire_picks): seeded SEED_RETIRE_DAYS ('age'), or seeded
    SEED_IDLE_MIN_DAYS with no upload for SEED_IDLE_DAYS ('idle'). At most
    SEED_RETIRE_PER_RUN per run, aged-out first. Files are always kept
    (11-15, the owner: "we're linking them, so we need to keep them"): Sonarr and
    Radarr import by hardlink (their logs show it), so deleting the download
    copy frees no space and only loses the chance to seed it again. The link
    count can't tell a hardlink from a copy here (shfs on /mnt/user always
    reports 1), so no per-file test is attempted. Never raises."""
    out = {'dry_run': dry_run, 'days': SEED_RETIRE_DAYS, 'idle_days': SEED_IDLE_DAYS,
           'idle_min_days': SEED_IDLE_MIN_DAYS, 'min_swarm': SEED_RETIRE_MIN_SWARM,
           'per_run': SEED_RETIRE_PER_RUN, 'eligible': 0, 'by_rule': {'age': 0, 'idle': 0},
           'candidates': [], 'removed': 0, 'removed_by_rule': {'age': 0, 'idle': 0},
           'files_deleted': 0, 'deferred': 0}
    if not _seed_retire_on():
        return out
    try:
        deluge_login()
        torrents = get_all_torrents(SEED_RETIRE_FIELDS, force=True)
    except Exception as e:
        log.error(f'Seed retirement: Deluge read failed: {e}')
        out['error'] = str(e)
        return out
    earners = deluge_trim.top_earners(torrents, SEED_KEEP_TOP_EARNERS)
    out['kept_earners'] = len(earners)
    every = deluge_trim.seed_retire_picks(torrents, SEED_RETIRE_LABELS, SEED_RETIRE_DAYS, SEED_RETIRE_MIN_SWARM,
                                          SEED_IDLE_DAYS, SEED_IDLE_MIN_DAYS, keep=earners)
    out['eligible'] = len(every)
    for _, rule in every:
        out['by_rule'][rule] += 1
    batch = every[:SEED_RETIRE_PER_RUN] if SEED_RETIRE_PER_RUN > 0 else every
    for h, rule in batch:
        t = torrents[h]
        idle = deluge_trim.idle_seconds(t)
        out['candidates'].append({'hash': h, 'name': t.get('name'), 'label': t.get('label'), 'rule': rule,
                                  'seeding_days': round(t['seeding_time'] / 86400, 1),
                                  'idle_days': None if idle is None else ('never uploaded' if idle == float('inf')
                                                                          else round(idle / 86400, 1)),
                                  'ratio': t.get('ratio'), 'swarm_seeds': t.get('total_seeds')})
        if dry_run:
            continue
        try:
            r = remove_torrent(h, remove_data=False, info=t)
        except Exception as e:
            log.warning(f'Seed retirement: removing {h} failed: {e}')
            continue
        if r == DEFERRED:
            out['deferred'] += 1
            continue
        out['removed'] += 1
        out['removed_by_rule'][rule] += 1
    if out['removed']:
        n_age, n_idle = out['removed_by_rule']['age'], out['removed_by_rule']['idle']
        log.info(f"Seed retirement: {out['removed']} retired ({n_age} aged out, {n_idle} idle; files kept), "
                 f"{out['eligible'] - out['removed']} eligible left")
        record_activity('cleanup', f"Retired {out['removed']} torrent(s) with >{SEED_RETIRE_MIN_SWARM} other seeds: "
                                   f"{n_age} seeded >= {SEED_RETIRE_DAYS}d, {n_idle} idle (no upload in "
                                   f"{SEED_IDLE_DAYS}d, seeded >= {SEED_IDLE_MIN_DAYS}d); stopped seeding, "
                                   f"files kept")
    return out


def _seed_retire_last_run():
    """Epoch seconds of the last scheduled run; None when never recorded or unreadable."""
    try:
        with open(SEED_RETIRE_STATE) as f:
            last = _json.load(f).get('last_run')
        return float(last) if isinstance(last, (int, float)) else None
    except (OSError, ValueError, AttributeError):
        return None


def _seed_retire_mark_run(now):
    try:
        with open(SEED_RETIRE_STATE, 'w') as f:
            _json.dump({'last_run': now}, f)
    except OSError as e:
        log.warning(f'Seed retirement: could not record the run time ({e}); a restart may run it early')


def seed_retire_first_wait(now, last_run, interval=None, first_delay=None):
    """Seconds before the first run after a start: at least first_delay, and not
    before last_run + interval, so a restart never adds an extra run. A last_run
    in the future (clock jump) counts as unknown rather than as a long wait."""
    interval = SEED_RETIRE_INTERVAL if interval is None else interval
    first_delay = SEED_RETIRE_FIRST_DELAY if first_delay is None else first_delay
    if last_run is None or last_run > now:
        return first_delay
    return max(first_delay, last_run + interval - now)


def seed_retire_scheduler():
    if not _seed_retire_on():
        log.info('Seed retirement off (SEED_RETIRE_DAYS=0 and SEED_IDLE_DAYS=0); preview with GET /retire-seeds')
        return
    wait = seed_retire_first_wait(time.time(), _seed_retire_last_run())
    log.info(f'Seed retirement: first run in {round(wait / 3600, 1)}h')
    time.sleep(wait)
    while True:
        _seed_retire_mark_run(time.time())
        retire_old_seeds()
        time.sleep(SEED_RETIRE_INTERVAL)

def _seed_activity_cfg():
    return seed_activity.make_cfg(SEED_DAYS, SEED_ACTIVE_DAYS, hnr_days=TL_HNR_DAYS)


def seed_activity_run(now=None):
    """One pass: sample every torrent's upload total, save the state, write the report JSON, log one counts line.
    Returns the report."""
    now = time.time() if now is None else now
    deluge_login()
    torrents = _deluge_rpc('core.get_torrents_status', [{}, ['total_uploaded', 'seeding_time', 'time_since_upload',
                           'is_finished', 'progress', 'label', 'tracker_host', 'ratio', 'state']]) or {}
    state = seed_activity.snapshot(seed_activity.load_state(SEED_ACTIVITY_STATE), torrents, now)
    seed_activity.save_state(SEED_ACTIVITY_STATE, state)
    rep = seed_activity.report(state, torrents, now, _seed_activity_cfg())
    seed_activity.save_report(SEED_ACTIVITY_REPORT, rep)
    log.info(seed_activity.summary_line(rep))
    return rep


def seed_activity_scheduler():
    time.sleep(SEED_ACTIVITY_FIRST_DELAY)
    while True:
        try:
            seed_activity_run()
        except Exception as e:
            log.warning(f'seed activity run failed ({type(e).__name__})')
        try:
            time.sleep(max(3600, SEED_ACTIVITY_INTERVAL))
        except Exception:
            time.sleep(21600)


def refresh_metadata_on_grab(data, source):
    """Best-effort metadata refresh on Grab.

    The owner hit this live: an episode downloaded but Sonarr refused to import
    because the episode title in its DB was still 'TBA' (metadata never
    refreshed after grab). Pulling fresh metadata at grab time via a
    RefreshSeries/RefreshMovie command fixes it. Best-effort only — any
    failure is logged and swallowed, never raised out of this function.
    """
    try:
        if source == 'Sonarr':
            series_id = (data.get('series') or {}).get('id')
            if not series_id:
                log.warning('refresh_metadata_on_grab: no series.id in Grab payload; skipping RefreshSeries')
                return
            requests.post(
                f'{SONARR_URL}/api/v3/command',
                headers={'X-Api-Key': SONARR_API_KEY, 'Content-Type': 'application/json'},
                json={'name': 'RefreshSeries', 'seriesId': series_id},
                timeout=20,
            ).raise_for_status()
        elif source == 'Radarr':
            movie_id = (data.get('movie') or {}).get('id')
            if not movie_id:
                log.warning('refresh_metadata_on_grab: no movie.id in Grab payload; skipping RefreshMovie')
                return
            requests.post(
                f'{RADARR_URL}/api/v3/command',
                headers={'X-Api-Key': RADARR_API_KEY, 'Content-Type': 'application/json'},
                json={'name': 'RefreshMovie', 'movieIds': [movie_id]},
                timeout=20,
            ).raise_for_status()
        else:
            log.warning(f'refresh_metadata_on_grab: unknown source {source!r}; skipping')
    except Exception as e:
        log.warning(f'refresh_metadata_on_grab ({source}) failed (best-effort): {e}')

# ── Routes ───────────────────────────────────────────────────────────────────


# ── Seedbox Radarr stand-down ────────────────────────────────────────────────
# Seerr adds a movie to the seedbox Radarr; home Radarr gets it through its RadarrImport list. Both then search: home's
# Usenet grab usually lands first, and the seedbox Radarr (torrents only, after its delay) grabs a torrent a day or two
# later anyway, because its own database never learns that home has the file. That torrent then sits in home's queue
# as "not an upgrade". With SB_RADARR_URL and SB_RADARR_API_KEY set, a movie home has a file for is unmonitored on the
# seedbox Radarr (only while it has no file there): at once when home imports it, and in an hourly sweep for the rest.
# Nothing is deleted or removed there. Unset (the default): off.
SB_RADARR_URL = os.environ.get('SB_RADARR_URL', '').strip().rstrip('/')
SB_RADARR_API_KEY = os.environ.get('SB_RADARR_API_KEY', '').strip()
SB_STANDDOWN_INTERVAL = int(os.environ.get('SB_STANDDOWN_INTERVAL', '3600'))


def _sb_radarr_on():
    return bool(SB_RADARR_URL and SB_RADARR_API_KEY)


def _sb_radarr_unmonitor(movies, why):
    """Unmonitor, on the seedbox Radarr, those of `movies` (its own records) that are monitored with no file there.
    Returns how many."""
    ids = sorted({m['id'] for m in movies
                  if isinstance(m, dict) and m.get('id') is not None and m.get('monitored') and not m.get('hasFile')})
    if not ids:
        return 0
    requests.put(f'{SB_RADARR_URL}/api/v3/movie/editor',
                 headers={'X-Api-Key': SB_RADARR_API_KEY, 'Content-Type': 'application/json'},
                 json={'movieIds': ids, 'monitored': False}, timeout=60).raise_for_status()
    log.info(f'[seedbox stand-down] {len(ids)} movie(s) unmonitored on the seedbox Radarr ({why})')
    record_activity('seedbox-stand-down', f'seedbox Radarr: {len(ids)} movie(s) unmonitored, home has the file ({why})')
    return len(ids)


def seedbox_radarr_stand_down(data):
    """Radarr Download webhook: home imported this movie, so the seedbox Radarr stops looking for it. Best-effort."""
    if not _sb_radarr_on():
        return 0
    tmdb_id = (data.get('movie') or {}).get('tmdbId')
    if not tmdb_id:
        return 0
    try:
        r = requests.get(f'{SB_RADARR_URL}/api/v3/movie', headers={'X-Api-Key': SB_RADARR_API_KEY},
                         params={'tmdbId': tmdb_id}, timeout=30)
        r.raise_for_status()
        return _sb_radarr_unmonitor([m for m in (r.json() or []) if m.get('tmdbId') == tmdb_id], 'imported at home')
    except Exception as e:  # noqa: BLE001
        log.warning(f'[seedbox stand-down] after an import: {type(e).__name__}')
        return 0


def seedbox_radarr_sweep():
    """Every movie home has a file for is unmonitored on the seedbox Radarr where it has none (imports whose webhook
    was missed, and what was there before this ran). Raises on a read failure: nothing is changed then."""
    if not _sb_radarr_on():
        return 0
    h = requests.get(f'{RADARR_URL}/api/v3/movie', headers={'X-Api-Key': RADARR_API_KEY}, timeout=180)
    h.raise_for_status()
    home_has = {m.get('tmdbId') for m in (h.json() or []) if m.get('hasFile') and m.get('tmdbId')}
    if not home_has:
        return 0
    sb = requests.get(f'{SB_RADARR_URL}/api/v3/movie', headers={'X-Api-Key': SB_RADARR_API_KEY}, timeout=180)
    sb.raise_for_status()
    return _sb_radarr_unmonitor([m for m in (sb.json() or []) if m.get('tmdbId') in home_has], 'sweep')


def seedbox_standdown_scheduler():
    if not _sb_radarr_on():
        log.info('[seedbox stand-down] off (SB_RADARR_URL or SB_RADARR_API_KEY unset)')
        return
    time.sleep(120)
    while True:
        try:
            seedbox_radarr_sweep()
        except Exception as e:  # noqa: BLE001
            log.warning(f'[seedbox stand-down] sweep failed: {type(e).__name__}')
        time.sleep(SB_STANDDOWN_INTERVAL)


@app.route('/webhook/radarr', methods=['POST'])
def radarr_webhook():
    data = request.get_json(force=True, silent=True) or {}
    event = data.get('eventType', '')
    log.info(f'Radarr event: {event} | isUpgrade: {data.get("isUpgrade")} | downloadId: {data.get("downloadId")}')
    if event == 'Grab':
        threading.Thread(target=glacier_on_grab, args=(data, 'Radarr'), daemon=True).start()
        threading.Thread(target=watch_on_grab, args=(data, 'Radarr'), daemon=True).start()
        threading.Thread(target=handle_grab, args=(data, 'Radarr'), daemon=True).start()
        threading.Thread(target=refresh_metadata_on_grab, args=(data, 'Radarr'), daemon=True).start()
    elif event == 'Download':
        threading.Thread(target=seedbox_radarr_stand_down, args=(data,), daemon=True).start()
        if data.get('isUpgrade'):
            threading.Thread(target=handle_upgrade_import, args=(data, 'Radarr'), daemon=True).start()
            threading.Thread(target=watch_on_import, args=(data, 'Radarr'), daemon=True).start()
            schedule_plex_stale_sweep()
        else:
            # Gap-fill imports arrive with isUpgrade=false but may wear an
            # -upgrade label from the grab throttle — flip it back.
            threading.Thread(target=handle_import_relabel, args=(data, 'Radarr'), daemon=True).start()
    return jsonify({'status': 'ok'}), 200

ASIAN_TV_ROOT = '/data/Media/TV Shows - Asian'
ASIAN_LANGUAGES = {'korean', 'japanese', 'chinese', 'cantonese', 'mandarin'}
# Overseerr user ids whose CJK requests belong in the Asian TV library. Overseerr's
# "Tag Requests" option tags each series it adds with a Sonarr tag labelled
# "<user id> - <display name>". Empty turns routing off.
ASIAN_TV_REQUESTERS = {s.strip() for s in os.environ.get('ASIAN_TV_REQUESTERS', '5').split(',') if s.strip()}


def _series_requester_ids(series):
    """Overseerr user ids found in the series' Sonarr tags ("<id> - <name>" labels)."""
    tag_ids = set(series.get('tags') or [])
    if not tag_ids:
        return set()
    resp = requests.get(f'{SONARR_URL}/api/v3/tag', headers={'X-Api-Key': SONARR_API_KEY}, timeout=20)
    resp.raise_for_status()
    out = set()
    for tag in resp.json() or []:
        if tag.get('id') in tag_ids:
            head, sep, _ = str(tag.get('label') or '').partition(' - ')
            if sep and head.strip().isdigit():
                out.add(head.strip())
    return out


def route_series_to_asian(data):
    """Route a newly added CJK series that an Asian TV requester asked for to the Asian TV library.

    Sonarr drops every new series into the default root. This pulls the fresh
    series record and moves the series, files included, to
    /data/Media/TV Shows - Asian only when both hold:
    - its originalLanguage is Korean/Japanese/Chinese (incl. Cantonese/Mandarin);
    - it carries the Overseerr requester tag of a user in ASIAN_TV_REQUESTERS.
    Language alone is not enough: mainstream CJK shows (Squid Game, Shogun)
    stay in TV Shows. Best-effort only: any failure is logged and swallowed,
    never raised out of the webhook thread. Returns the Asian root on a
    successful move, else None.
    """
    try:
        series_id = (data.get('series') or {}).get('id')
        if not series_id or not ASIAN_TV_REQUESTERS:
            return None
        resp = requests.get(
            f'{SONARR_URL}/api/v3/series/{series_id}',
            headers={'X-Api-Key': SONARR_API_KEY}, timeout=20,
        )
        resp.raise_for_status()
        series = resp.json() or {}
        language = (series.get('originalLanguage') or {}).get('name', '')
        if str(language).lower() not in ASIAN_LANGUAGES:
            return None
        if not (_series_requester_ids(series) & ASIAN_TV_REQUESTERS):
            log.info(f'Series {series_id} ({language}) has no Asian TV requester tag; leaving it in its root')
            return None
        root = (series.get('rootFolderPath') or '').strip().lower()
        if root == ASIAN_TV_ROOT.lower():
            log.info(f'Series {series_id} already in Asian root; skipping move')
            return None
        requests.put(
            f'{SONARR_URL}/api/v3/series/editor',
            headers={'X-Api-Key': SONARR_API_KEY, 'Content-Type': 'application/json'}, timeout=60,
            json={'seriesIds': [series_id], 'rootFolderPath': ASIAN_TV_ROOT, 'moveFiles': True},
        ).raise_for_status()
        log.info(f'Routed series {series_id} ({language}) to {ASIAN_TV_ROOT}')
        return ASIAN_TV_ROOT
    except Exception as e:
        # Best-effort: log and fall through to the implicit None return.
        log.warning(f'route_series_to_asian failed (best-effort): {e}')

@app.route('/webhook/sonarr', methods=['POST'])
def sonarr_webhook():
    data = request.get_json(force=True, silent=True) or {}
    event = data.get('eventType', '')
    log.info(f'Sonarr event: {event} | isUpgrade: {data.get("isUpgrade")} | downloadId: {data.get("downloadId")}')
    if event == 'Grab':
        threading.Thread(target=glacier_on_grab, args=(data, 'Sonarr'), daemon=True).start()
        threading.Thread(target=watch_on_grab, args=(data, 'Sonarr'), daemon=True).start()
        threading.Thread(target=handle_grab, args=(data, 'Sonarr'), daemon=True).start()
        threading.Thread(target=refresh_metadata_on_grab, args=(data, 'Sonarr'), daemon=True).start()
    elif event == 'SeriesAdd':
        # New series land in the default root; route an Asian TV requester's CJK ones to the Asian library.
        threading.Thread(target=route_series_to_asian, args=(data,), daemon=True).start()
    elif event == 'Download':
        if data.get('isUpgrade'):
            threading.Thread(target=handle_upgrade_import, args=(data, 'Sonarr'), daemon=True).start()
            threading.Thread(target=watch_on_import, args=(data, 'Sonarr'), daemon=True).start()
            schedule_plex_stale_sweep()
        else:
            # Gap-fill imports arrive with isUpgrade=false but may wear an
            # -upgrade label from the grab throttle — flip it back.
            threading.Thread(target=handle_import_relabel, args=(data, 'Sonarr'), daemon=True).start()
    return jsonify({'status': 'ok'}), 200

# ── Seerr request -> home import lists ───────────────────────────────────────
# While another Sonarr/Radarr pair takes the requests (a move to a seedbox), the home arrs learn about new
# items only through Sonarr/Radarr-type import lists, which each arr fetches at most every 15 minutes. A
# download that finishes before that fetch has no movie/series at home and needs manual import. Seerr's
# webhook on approval syncs those lists at once, twice (the other arr may still be adding the item on the
# first pass). Other list kinds are untouched; with no such list (normal running) this does nothing.
SEERR_SYNC_AT = (20, 120)                      # seconds after the webhook
_SEERR_SYNC_TYPES = {'MEDIA_APPROVED', 'MEDIA_AUTO_APPROVED'}
_ARR_LIST_KINDS = {'Sonarr': 'SonarrImport', 'Radarr': 'RadarrImport'}


def sync_arr_import_lists(who):
    """Start every enabled, auto-adding Sonarr/Radarr-type import list on the home arr. Returns how many."""
    url, key = (SONARR_URL, SONARR_API_KEY) if who == 'Sonarr' else (RADARR_URL, RADARR_API_KEY)
    if not key:
        return 0
    resp = requests.get(f'{url}/api/v3/importlist', headers={'X-Api-Key': key}, timeout=20)
    resp.raise_for_status()
    n = 0
    for lst in resp.json() or []:
        auto = lst.get('enableAutomaticAdd', lst.get('enableAuto', False))   # Sonarr / Radarr field names
        if lst.get('implementation') != _ARR_LIST_KINDS[who] or not lst.get('enabled', True) or not auto:
            continue
        requests.post(f'{url}/api/v3/command', headers={'X-Api-Key': key},
                      json={'name': 'ImportListSync', 'definitionId': lst['id']}, timeout=20).raise_for_status()
        n += 1
    return n


def _seerr_sync_job(whos, sleep=time.sleep):
    waited = 0
    for at in SEERR_SYNC_AT:
        sleep(max(0, at - waited))
        waited = at
        for who in whos:
            try:
                n = sync_arr_import_lists(who)
                if n:
                    log.info(f'[seerr-sync] {who}: {n} import list(s) synced')
            except Exception as e:  # noqa: BLE001
                log.warning(f'[seerr-sync] {who}: list sync failed ({type(e).__name__})')


# Seerr allows one webhook URL. SEERR_FORWARD_URL (optional) passes every POST on to the receiver that used
# to own it: same raw body and Content-Type, Authorization only from SEERR_FORWARD_AUTH (the whole header
# value). Runs on a background thread and never changes the reply to Seerr. The URL and auth are never logged.
SEERR_FORWARD_LOOP_HEADER = 'X-Arr-Webhook-Forwarded'


def _seerr_forward_url_checked(raw):
    raw = (raw or '').strip()
    if not raw:
        return ''
    if not re.match(r'^https?://[^/\s]', raw, re.I):
        log.warning('SEERR_FORWARD_URL is not an http(s) URL; Seerr forwarding is off')
        return ''
    return raw


SEERR_FORWARD_URL = _seerr_forward_url_checked(os.environ.get('SEERR_FORWARD_URL'))
SEERR_FORWARD_AUTH = os.environ.get('SEERR_FORWARD_AUTH', '')


def _seerr_forward_job(body, content_type, kind):
    """POST the raw Seerr body onward; one retry on a connection error or 5xx. Logs status/error class only."""
    headers = {SEERR_FORWARD_LOOP_HEADER: '1'}
    if content_type:
        headers['Content-Type'] = content_type
    if SEERR_FORWARD_AUTH:
        headers['Authorization'] = SEERR_FORWARD_AUTH
    outcome = 'error'
    for _attempt in (1, 2):
        try:
            r = requests.post(SEERR_FORWARD_URL, data=body, headers=headers, timeout=(5, 10))
            outcome = str(r.status_code)
            if r.status_code < 500:
                break
        except Exception as e:  # noqa: BLE001
            outcome = type(e).__name__
    log.info(f'Seerr forward: {outcome} ({kind or "?"})')


@app.route('/webhook/seerr', methods=['POST'])
def seerr_webhook():
    raw = request.get_data()
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        data = {}
    kind = str(data.get('notification_type') or '')
    log.info(f'Seerr event: {kind or "?"}')
    if SEERR_FORWARD_URL and request.headers.get(SEERR_FORWARD_LOOP_HEADER) != '1':
        try:
            threading.Thread(target=_seerr_forward_job, args=(raw, request.content_type, kind), daemon=True).start()
        except Exception as e:  # noqa: BLE001
            log.warning(f'Seerr forward not started: {type(e).__name__}')
    if kind in _SEERR_SYNC_TYPES:
        mt = str((data.get('media') or {}).get('media_type') or '').lower()
        whos = ['Radarr'] if mt == 'movie' else ['Sonarr'] if mt == 'tv' else ['Sonarr', 'Radarr']
        threading.Thread(target=_seerr_sync_job, args=(whos,), daemon=True).start()
    return jsonify({'status': 'ok'}), 200

@app.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok'}), 200


# ── Review digest ─────────────────────────────────────────────────────────────
# Running tracker of everything the automation has done, reviewable whenever
# the user is ready (deliberately NOT a push notification). GET /digest shows
# activity since the last review; POST /digest/reviewed marks it read.

def _digest_state():
    try:
        with open(DIGEST_STATE) as f:
            return _json.load(f)
    except (OSError, ValueError):
        return {}

def _llm_below_target_lines():
    """Digest lines for LLM kinds below target over the last 7 days; empty when all are on target."""
    try:
        stats = llm_advisor.llm_stats(llm_advisor.read_decision_rows(LLM_DECISIONS_LOG))
        lines = llm_advisor.llm_stats_lines(stats)
        return [ln + ' [' + '; '.join(stats[ln.split(':', 1)[0]]['below_target']) + ']'
                for ln in lines if stats[ln.split(':', 1)[0]]['below_target']]
    except Exception:
        return []


def _digest_entries(since_iso=None):
    entries = []
    try:
        with open(ACTIVITY_LOG) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = _json.loads(line)
                except ValueError:
                    continue
                if since_iso and e.get('ts', '') <= since_iso:
                    continue
                entries.append(e)
    except OSError:
        pass
    return entries

PLEX_DIGEST_STATE = os.path.join(os.path.dirname(DIGEST_STATE) or '.', 'plex-digest-posted.json')
# written by the server's plex-scan-repo-update.sh; the folder is mounted read-only (the repo's key folder is not)
SCAN_REPO_STATUS = os.environ.get('SCAN_REPO_STATUS', '/scan-repo/status.json')


def plex_digest_scheduler():
    """Hourly: post yesterday's and today's plex tiering error counts to the home queue's daily email digest
    (plex_digest.py). Off unless DIGEST_QUEUE_URL and DIGEST_QUEUE_TOKEN are both set."""
    on = plex_digest.enabled()
    log.info(f'[plex-digest] {"on" if on else "off"}')
    if not on:
        return
    time.sleep(300)  # let the app finish booting first
    while True:
        try:
            now = datetime.now()  # naive, this container's zone: the same clock record_activity stamps with
            entries = _digest_entries((now - timedelta(days=2)).isoformat(timespec='seconds'))
            # the queue's day is the host's calendar day (it builds yesterday's email at 05:07 host time and refuses a
            # day after its own today), and this container runs on UTC: count and name days in the host's zone
            host = _glacier_now_dt().tzinfo
            plex_digest.tick(entries, now, PLEX_DIGEST_STATE, tz=host, scan_status=SCAN_REPO_STATUS)
        except Exception as e:
            log.warning(f'[plex-digest] tick failed ({type(e).__name__})')
        time.sleep(3600)


@app.route('/digest', methods=['GET'])
def digest():
    state = _digest_state()
    since = state.get('last_reviewed_at')
    show_all = request.args.get('all', '').lower() in ('1', 'true', 'yes')
    entries = _digest_entries(None if show_all else since)
    entries.reverse()  # newest first
    if request.args.get('format') == 'json':
        return jsonify({'ok': True, 'since': since, 'count': len(entries), 'entries': entries,
                        'unregistered': _unregistered_report, 'arr_health': _arr_health_load(),
                        'llm_below_target': _llm_below_target_lines()})

    counts = {}
    for e in entries:
        counts[e.get('category', '?')] = counts.get(e.get('category', '?'), 0) + 1
    summary = ' · '.join(f'{v} {k}' for k, v in sorted(counts.items())) or 'nothing new'
    rows = ''.join(
        f"<tr><td class='ts'>{e.get('ts','')}</td>"
        f"<td class='cat cat-{e.get('category','')}'>{e.get('category','')}</td>"
        f"<td>{e.get('summary','').replace('<','&lt;')}</td></tr>"
        for e in entries
    )
    return f'''<!doctype html><html><head><title>plex-automation digest</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body {{ background:#0e1216; color:#cdd6e0; font: 14px/1.5 -apple-system, sans-serif; margin: 2rem auto; max-width: 900px; padding: 0 1rem; }}
h1 {{ font-size: 1.3rem; }} .sub {{ color:#7a8794; margin-bottom: 1rem; }}
table {{ width:100%; border-collapse: collapse; }}
td {{ padding: 4px 8px; border-bottom: 1px solid #1c2530; vertical-align: top; }}
.ts {{ color:#7a8794; white-space: nowrap; }}
.cat {{ white-space: nowrap; font-weight: 600; }}
.cat-import-stuck {{ color:#ff6b6b; }} .cat-import-rescue {{ color:#ffd166; }}
.cat-supersede {{ color:#66d9ef; }} .cat-cleanup {{ color:#a9dc76; }}
.cat-dedup {{ color:#c39ac9; }} .cat-relabel {{ color:#78dce8; }}
button {{ background:#2563eb; color:#fff; border:0; border-radius:6px; padding:8px 14px; font-size:14px; cursor:pointer; }}
a {{ color:#78dce8; }}
</style></head><body>
<h1>plex-automation — activity since last review</h1>
<div class="sub">{len(entries)} item(s): {summary}
{f" · reviewed up to {since}" if since and not show_all else ""}
· <a href="/digest?all=1">show everything</a></div>
<form method="post" action="/digest/reviewed"><button type="submit">Mark all reviewed</button></form>
<table>{rows or "<tr><td>Nothing to review 🎉</td></tr>"}</table>
{_digest_unregistered_html()}
{_digest_arr_health_html()}
{_digest_abandoned_html()}
{_digest_llm_html()}
</body></html>'''

@app.route('/digest/reviewed', methods=['POST'])
def digest_reviewed():
    state = _digest_state()
    state['last_reviewed_at'] = datetime.now().isoformat(timespec='seconds')
    try:
        with open(DIGEST_STATE, 'w') as f:
            _json.dump(state, f)
    except OSError as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    if request.headers.get('Accept', '').startswith('application/json'):
        return jsonify({'ok': True, 'last_reviewed_at': state['last_reviewed_at']})
    return '<meta http-equiv="refresh" content="0;url=/digest">', 200

# Debug: look up torrents in Deluge whose name contains ?name=<substr>
# and report save_path + files. Useful when a Radarr import fails with
# "no video files found" and you need to see what Deluge thinks it
# downloaded and where.
# Radarr expects completed downloads to live at
# <save_path>/<torrent_name>/... but Deluge saves single-file torrents
# bare at <save_path>/<name>.mkv. Radarr then tries to scan the file
# as if it were a directory and fails with "no video files found".
#
# This endpoint walks every Radarr/Sonarr-labeled Deluge torrent, and
# for any single-file bare torrent, creates <save_path>/<name-stem>/
# and hardlinks the file into it. Deluge keeps seeding the original
# untouched; Radarr's next import scan now finds the file where it
# expects. Dry-run by default; pass ?apply=1 to actually fix.
@app.route('/fix-bare-torrents', methods=['POST'])
def fix_bare_torrents():
    apply_ = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    # Downloads dir inside this container — should match wherever Deluge
    # writes to on the host, seen through this container's bind mount.
    downloads_root = os.environ.get('DOWNLOADS_MOUNT', '/data/Downloads')
    if not os.path.isdir(downloads_root):
        return jsonify({'ok': False, 'error': f'DOWNLOADS_MOUNT not a dir: {downloads_root}'}), 400
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'save_path', 'files', 'label', 'progress']],
                'id': 77,
            },
            timeout=15,
        )
        resp.raise_for_status()
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    fixed = []
    skipped = []
    errors = []
    for h, info in (resp.json().get('result') or {}).items():
        label = (info.get('label') or '')
        if label not in ('radarr', 'radarr-upgrade', 'sonarr', 'sonarr-upgrade'):
            continue
        if (info.get('progress') or 0) < 100:
            continue
        files = info.get('files') or []
        if len(files) != 1:
            continue
        file_rel = files[0].get('path') if isinstance(files[0], dict) else str(files[0])
        if not file_rel or '/' in file_rel:  # already inside a subfolder
            continue
        deluge_save = info.get('save_path') or ''
        # Translate Deluge's host path to our container's mount. Simplest
        # assumption: Deluge's save_path suffix after /Downloads/ matches
        # ours. So map /data/Downloads/Complete → downloads_root + suffix.
        # Since our container mounts the same /data/Downloads, the paths
        # already match — no translation needed.
        src = os.path.join(deluge_save, file_rel)
        if not os.path.isfile(src):
            errors.append({'hash': h, 'reason': f'source not found: {src}'})
            continue
        stem = file_rel.rsplit('.', 1)[0]  # drop extension
        target_dir = os.path.join(deluge_save, stem)
        target = os.path.join(target_dir, file_rel)
        if os.path.exists(target):
            skipped.append({'hash': h, 'reason': 'already wrapped', 'target': target})
            continue
        if not apply_:
            fixed.append({'hash': h, 'name': info.get('name'), 'action': 'would wrap', 'target': target})
            continue
        try:
            os.makedirs(target_dir, exist_ok=True)
            os.link(src, target)
            fixed.append({'hash': h, 'name': info.get('name'), 'action': 'wrapped', 'target': target})
            log.info(f'fix-bare-torrents: hardlinked {src} → {target}')
        except OSError as e:
            errors.append({'hash': h, 'reason': str(e), 'target': target})
    return jsonify({
        'ok': True,
        'dry_run': not apply_,
        'fixed_count': len(fixed),
        'skipped_count': len(skipped),
        'error_count': len(errors),
        'fixed': fixed,
        'skipped': skipped,
        'errors': errors,
    }), 200

# Nuclear cleanup: remove every Deluge torrent that either (a) has
# incomplete data (progress < 100 or files missing) or (b) is NOT
# labeled radarr/radarr-upgrade. Use before a full re-grab pass so
# Radarr's search starts from a clean slate.
#
# Dry-run by default — hit with ?apply=1 to actually delete.
@app.route('/purge-non-radarr', methods=['POST'])
def purge_non_radarr():
    apply_ = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    keep_labels = {
        s.strip().lower() for s in
        request.args.get('keep', 'radarr,radarr-upgrade,superseded').split(',')
        if s.strip()
    } | {GLACIER_HOLD_LABEL, WATCH_HOLD_LABEL}
    # A torrent is treated as "broken" when its progress is below this
    # threshold. Default 100 (anything not fully downloaded). Pass
    # ?broken_below=1 to only sweep the truly-never-started zeros while
    # leaving partial downloads alone.
    try:
        broken_below = float(request.args.get('broken_below', '100'))
    except ValueError:
        broken_below = 100.0
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'label', 'progress', 'state', 'total_size']],
                'id': 55,
            },
            timeout=20,
        )
        resp.raise_for_status()
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500

    to_purge = []
    keep_healthy = []
    for h, info in (resp.json().get('result') or {}).items():
        label = (info.get('label') or '').lower()
        progress = info.get('progress') or 0
        broken = progress < broken_below
        wrong_label = label not in keep_labels
        if broken or wrong_label:
            to_purge.append({
                'hash': h,
                'name': info.get('name'),
                'label': info.get('label'),
                'progress': progress,
                'reason': 'broken' if broken else 'wrong_label',
                'size_gb': round((info.get('total_size') or 0) / (1024**3), 2),
            })
        else:
            keep_healthy.append(h)

    removed = 0
    deferred = 0
    errors = []
    if apply_:
        # Remove with data. Batch in chunks so we don't hammer Deluge.
        BATCH = 25
        hashes = [t['hash'] for t in to_purge]
        for i in range(0, len(hashes), BATCH):
            chunk = hashes[i:i + BATCH]
            for h in chunk:
                try:
                    r = remove_torrent(h)
                    if r == DEFERRED:
                        deferred += 1
                    else:
                        removed += 1
                except Exception as e:
                    errors.append({'hash': h, 'error': str(e)})
        log.info(f'purge-non-radarr: removed {removed}, {deferred} deferred, {len(errors)} errors')

    return jsonify({
        'ok': True,
        'dry_run': not apply_,
        'keep_labels': sorted(keep_labels),
        'purge_count': len(to_purge),
        'keep_count': len(keep_healthy),
        'removed': removed,
        'deferred': deferred,
        'error_count': len(errors),
        'purge_sample': to_purge[:20],  # first 20 for preview; full list too big to dump
        'purge_total_gb': round(sum(t['size_gb'] for t in to_purge), 2),
    }), 200

# Radarr-side inspection: shows movie state (hasFile, tracked path,
# monitored, queue entries, recent import/grab history) for anything
# matching ?name=<substr>. Complement to /deluge-lookup.
@app.route('/radarr-lookup', methods=['GET'])
def radarr_lookup():
    q = (request.args.get('name') or '').lower()
    if not q:
        return jsonify({'ok': False, 'error': 'name query param required'}), 400
    if not RADARR_API_KEY:
        return jsonify({'ok': False, 'error': 'no RADARR_API_KEY'}), 400
    try:
        r = requests.get(
            f'{RADARR_URL}/api/v3/movie',
            headers={'X-Api-Key': RADARR_API_KEY},
            timeout=20,
        )
        r.raise_for_status()
        movies = [m for m in r.json() if q in (m.get('title') or '').lower()]
    except Exception as e:
        return jsonify({'ok': False, 'error': f'movie lookup failed: {e}'}), 500
    out = []
    for m in movies:
        mid = m.get('id')
        entry = {
            'id': mid,
            'title': m.get('title'),
            'year': m.get('year'),
            'monitored': m.get('monitored'),
            'hasFile': m.get('hasFile'),
            'tracked_file': (m.get('movieFile') or {}).get('relativePath'),
            'path': m.get('path'),
        }
        # Recent history: what has Radarr done with this movie
        try:
            h = requests.get(
                f'{RADARR_URL}/api/v3/history/movie',
                headers={'X-Api-Key': RADARR_API_KEY},
                params={'movieId': mid},
                timeout=15,
            )
            h.raise_for_status()
            events = h.json()
            events.sort(key=lambda e: e.get('date', ''), reverse=True)
            entry['history'] = [
                {
                    'date': e.get('date'),
                    'event': e.get('eventType'),
                    'source_title': e.get('sourceTitle'),
                    'download_id': e.get('downloadId'),
                }
                for e in events[:10]
            ]
        except Exception as e:
            entry['history_error'] = str(e)
        # Queue entries
        try:
            q_resp = requests.get(
                f'{RADARR_URL}/api/v3/queue',
                headers={'X-Api-Key': RADARR_API_KEY},
                params={'pageSize': 500, 'movieId': mid},
                timeout=15,
            )
            q_resp.raise_for_status()
            entry['queue'] = [
                {
                    'title': rec.get('title'),
                    'status': rec.get('status'),
                    'trackedDownloadState': rec.get('trackedDownloadState'),
                    'errorMessage': rec.get('errorMessage'),
                    'protocol': rec.get('protocol'),
                }
                for rec in (q_resp.json().get('records') or [])
                if rec.get('movieId') == mid
            ]
        except Exception as e:
            entry['queue_error'] = str(e)
        out.append(entry)
    return jsonify({'ok': True, 'count': len(out), 'movies': out}), 200

# Find Radarr-tracked movie files that DON'T have a matching torrent in
# Deluge. These are movies you have on disk but aren't currently seeding
# — either older imports from before the arr setup, or files where the
# torrent was removed. Useful for deciding what to re-search / re-grab.
@app.route('/no-seed-check', methods=['GET'])
def no_seed_check():
    if not RADARR_API_KEY:
        return jsonify({'ok': False, 'error': 'no RADARR_API_KEY'}), 400
    try:
        r = requests.get(
            f'{RADARR_URL}/api/v3/movie',
            headers={'X-Api-Key': RADARR_API_KEY},
            timeout=30,
        )
        r.raise_for_status()
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Radarr fetch failed: {e}'}), 500
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'files']],
                'id': 44,
            },
            timeout=15,
        )
        resp.raise_for_status()
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Deluge fetch failed: {e}'}), 500
    seed_basenames = set()
    for h, info in (resp.json().get('result') or {}).items():
        n = info.get('name')
        if n:
            seed_basenames.add(os.path.basename(n))
        for f in (info.get('files') or []):
            p = f.get('path') if isinstance(f, dict) else str(f)
            if p:
                seed_basenames.add(os.path.basename(p))
    unseeded = []
    for m in r.json():
        if not m.get('hasFile'):
            continue
        mf = m.get('movieFile') or {}
        rel = mf.get('relativePath') or (mf.get('path') or '')
        base = os.path.basename(rel) if rel else ''
        if not base:
            continue
        if base in seed_basenames:
            continue
        unseeded.append({
            'id': m.get('id'),
            'title': m.get('title'),
            'year': m.get('year'),
            'tracked_file': base,
            'size_gb': round((mf.get('size') or 0) / (1024**3), 2),
        })
    total_gb = round(sum(u['size_gb'] for u in unseeded), 2)
    return jsonify({
        'ok': True,
        'radarr_with_file': sum(1 for m in r.json() if m.get('hasFile')),
        'seeding_files': len(seed_basenames),
        'unseeded_count': len(unseeded),
        'unseeded_total_gb': total_gb,
        'unseeded': unseeded,
    }), 200

# Delete a curated list of paths under the movies library. POST body is
# newline-separated paths (or JSON {"paths":[...]}). Any path outside
# MOVIES_LIBRARY is rejected — safety guard against typos. Dry-run by
# default; ?apply=1 to actually remove.
@app.route('/delete-paths', methods=['POST'])
def delete_paths():
    apply_ = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('paths'), list):
        return jsonify({'ok': False, 'error': 'body must be JSON {"paths": [...]}'}), 400
    paths = [p for p in data['paths'] if isinstance(p, str) and p.strip()]
    if not paths:
        return jsonify({'ok': False, 'error': 'no paths provided in body'}), 400

    lib_root = os.path.realpath(MOVIES_LIBRARY)
    results = {'deleted': [], 'skipped': [], 'errors': []}
    playing = stream_guard() if apply_ else (lambda _p: False)
    for p in paths:
        real = os.path.realpath(p)
        if not real.startswith(lib_root + os.sep) and real != lib_root:
            results['errors'].append({'path': p, 'reason': f'outside MOVIES_LIBRARY ({lib_root})'})
            continue
        if not os.path.isfile(real):
            results['skipped'].append({'path': p, 'reason': 'not a file / already gone'})
            continue
        if not apply_:
            results['deleted'].append({'path': p, 'action': 'would delete'})
            continue
        if playing(real):
            results['skipped'].append({'path': p, 'reason': 'playing now (or Plex unreadable); try again later'})
            continue
        try:
            os.remove(real)
            results['deleted'].append({'path': p, 'action': 'deleted'})
            log.info(f'delete-paths: removed {p}')
        except OSError as e:
            results['errors'].append({'path': p, 'reason': str(e)})
    return jsonify({
        'ok': True,
        'dry_run': not apply_,
        'received': len(paths),
        'deleted_count': len(results['deleted']),
        'skipped_count': len(results['skipped']),
        'error_count': len(results['errors']),
        'results': results,
    }), 200

@app.route('/deluge-lookup', methods=['GET', 'POST'])
def deluge_lookup():
    q = (request.args.get('name') or '').lower()
    if not q:
        return jsonify({'ok': False, 'error': 'name query param required'}), 400
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'save_path', 'files', 'label', 'progress', 'state']],
                'id': 99,
            },
            timeout=15,
        )
        resp.raise_for_status()
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    hits = []
    for h, info in (resp.json().get('result') or {}).items():
        if q in (info.get('name') or '').lower():
            hits.append({
                'hash': h,
                'name': info.get('name'),
                'label': info.get('label'),
                'save_path': info.get('save_path'),
                'state': info.get('state'),
                'progress': info.get('progress'),
                'files': [f.get('path') if isinstance(f, dict) else str(f) for f in (info.get('files') or [])],
            })
    return jsonify({'ok': True, 'count': len(hits), 'hits': hits}), 200

AUTO_RESCUE_MAX_ATTEMPTS = 6  # ~90 min at 15-min intervals
AUTO_RESCUE_AI_TRIES = 2      # then up to 2 LLM-checked ManualImports, one per pass, before asking a person
RESCUE_STATE_PATH = os.environ.get('RESCUE_STATE_PATH', '/data/rescue_attempts.json')

def _load_rescue_state():
    """(attempts dict hash->int, gave_up set of hashes) from RESCUE_STATE_PATH; empty on any error."""
    attempts = {}
    gave_up = set()
    try:
        with open(RESCUE_STATE_PATH) as f:
            data = _json.load(f)
        if isinstance(data, dict):
            for k, v in data.get('attempts', {}).items():
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool):
                    attempts[k] = v
            for item in data.get('gave_up', []):
                if isinstance(item, str):
                    gave_up.add(item)
    except Exception:
        return {}, set()
    return attempts, gave_up

_rescue_attempts, _rescue_gave_up = _load_rescue_state()

def _save_rescue_state():
    """Write rescue state to RESCUE_STATE_PATH. Never raises."""
    try:
        tmp = RESCUE_STATE_PATH + '.tmp'
        data = {'attempts': dict(_rescue_attempts), 'gave_up': sorted(_rescue_gave_up)}
        with open(tmp, 'w') as f:
            _json.dump(data, f)
        os.replace(tmp, RESCUE_STATE_PATH)
    except Exception as e:
        log.warning(f'_save_rescue_state failed: {e}')

# Detect "grabbed but never imported" torrents and fire a scan to
# recover them. Radarr/Sonarr sometimes silently drop imports (folder
# name mismatch, transient path glitch, etc). This walks Deluge for
# completed radarr/sonarr-labeled torrents, cross-references the
# download_id against the *arr history, and if a `grabbed` event has
# no matching downloadFolderImported / downloadFolderImported after
# it, we call DownloadedMoviesScan / DownloadedEpisodesScan against
# the save_path so Radarr/Sonarr re-attempts the import.
def _rescue_ai_import(service, h, info, records):
    """After the scans failed: the same LLM-checked ManualImport the importBlocked path uses, built from the last grab.
    ('imported'|'pending'|'not_needed'|'refused', detail)."""
    grabs = sorted((r for r in records if r.get('eventType') == 'grabbed'), key=lambda r: r.get('date') or '')
    if not grabs:
        return 'refused', 'no grab record'
    last = grabs[-1]
    record = {
        'downloadId': h.upper(),
        'title': last.get('sourceTitle') or info.get('name') or '',
        'folder': os.path.join(info.get('save_path') or '', info.get('name') or '') if info.get('save_path') else '',
    }
    if service == 'sonarr':
        record.update(seriesId=last.get('seriesId'), episodeId=last.get('episodeId'))
        ok, detail = _try_sonarr_manual_import(record)
    else:
        record['movieId'] = last.get('movieId')
        ok, detail = _try_radarr_manual_import(record)
    if ok:
        return 'imported', detail
    if detail == IMPORT_LLM_PENDING:
        return 'pending', detail
    if detail.startswith(IMPORT_NOT_NEEDED):
        return 'not_needed', detail
    return 'refused', detail

def _auto_rescue(service, dry_run=False):
    if service == 'radarr':
        url, key = RADARR_URL, RADARR_API_KEY
        labels = {'radarr', 'radarr-upgrade'}
        history_path = '/api/v3/history'
        scan_cmd = 'DownloadedMoviesScan'
        import_event = 'downloadFolderImported'
    elif service == 'sonarr':
        url, key = SONARR_URL, SONARR_API_KEY
        labels = {'sonarr', 'sonarr-upgrade'}
        history_path = '/api/v3/history'
        scan_cmd = 'DownloadedEpisodesScan'
        import_event = 'downloadFolderImported'
    else:
        return {'ok': False, 'error': f'unknown service {service}'}
    if not key:
        return {'ok': False, 'error': f'no {service.upper()}_API_KEY'}
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'label', 'save_path', 'progress']],
                'id': 61,
            },
            timeout=30,
        )
        resp.raise_for_status()
        torrents = resp.json().get('result') or {}
    except Exception as e:
        return {'ok': False, 'error': f'deluge fetch failed: {e}'}
    stuck = []
    triggered = []
    skipped_reasons = {'not_labeled': 0, 'not_complete': 0, 'no_grab': 0, 'already_imported': 0, 'max_attempts': 0, 'library': 0,
                       'watch_hold': 0}
    active_hashes = set()
    for h, info in torrents.items():
        if (info.get('label') or '').lower() not in labels:
            skipped_reasons['not_labeled'] += 1
            continue
        if (info.get('progress') or 0) < 99.0:
            skipped_reasons['not_complete'] += 1
            continue
        # Library torrents are skipped entirely (no requests)
        if is_library_path(info.get('save_path')):
            skipped_reasons['library'] += 1
            continue
        try:
            hr = requests.get(
                f'{url}{history_path}',
                headers={'X-Api-Key': key},
                params={'downloadId': h.upper(), 'pageSize': 50},
                timeout=20,
            )
            hr.raise_for_status()
            records = hr.json().get('records') or []
        except Exception as e:
            log.warning(f'auto-rescue: history lookup for {h[:8]} failed: {e}')
            continue
        grabbed_dates = [r.get('date') for r in records if r.get('eventType') == 'grabbed']
        imported_dates = [r.get('date') for r in records if r.get('eventType') == import_event]
        if not grabbed_dates:
            skipped_reasons['no_grab'] += 1
            continue
        last_grab = max(grabbed_dates)
        last_import = max(imported_dates) if imported_dates else ''
        # Manual DownloadedMoviesScan strips the downloadId from the
        # resulting downloadFolderImported event, so history?downloadId
        # can miss legit imports. Fall back to matching by sourceTitle
        # substring against the torrent name — cross-references any
        # import in the movie's full history whose sourceTitle looks
        # like this torrent.
        if not last_import:
            try:
                tname_key = (info.get('name') or '').lower().replace('.', ' ').replace('_', ' ').strip()
                if tname_key:
                    hr2 = requests.get(
                        f'{url}{history_path}',
                        headers={'X-Api-Key': key},
                        params={'sourceTitle': info.get('name'), 'pageSize': 50},
                        timeout=20,
                    )
                    if hr2.ok:
                        alt_imports = [
                            r.get('date') for r in (hr2.json().get('records') or [])
                            if r.get('eventType') == import_event
                            and tname_key[:40] in (r.get('sourceTitle') or '').lower().replace('.', ' ').replace('_', ' ')
                        ]
                        if alt_imports:
                            last_import = max(alt_imports)
            except Exception as e:
                log.debug(f'auto-rescue: sourceTitle fallback failed for {h[:8]}: {e}')
        if last_import >= last_grab:
            skipped_reasons['already_imported'] += 1
            _rescue_attempts.pop(h, None)
            _rescue_gave_up.discard(h)
            continue
        active_hashes.add(h)
        if not dry_run and watch_gate(h):
            skipped_reasons['watch_hold'] += 1   # someone is watching the old copy, or it is being mapped
            continue
        attempts = _rescue_attempts.get(h, 0)
        if attempts >= AUTO_RESCUE_MAX_ATTEMPTS:
            skipped_reasons['max_attempts'] += 1
            if h in _rescue_gave_up or dry_run:
                continue
            name = info.get('name')
            detail = f'ManualImport queued {AUTO_RESCUE_AI_TRIES}x but no import was recorded'
            if attempts - AUTO_RESCUE_MAX_ATTEMPTS < AUTO_RESCUE_AI_TRIES:
                outcome, detail = _rescue_ai_import(service, h, info, records)
                if outcome == 'pending':
                    continue  # the local model is still loading; ask again next pass
                if outcome == 'imported':
                    _rescue_attempts[h] = attempts + 1
                    log.info(f'auto-rescue {service}: scans failed, LLM-checked ManualImport queued for "{name}" -- {detail}')
                    record_activity('import-rescue', f'auto-rescue {service}: LLM-checked manual import of "{name}"')
                    continue
                if outcome == 'not_needed':
                    log.info(f'auto-rescue {service}: "{name}" -- {detail}; done, nothing for a person to do')
                    record_activity('rescue-not-needed', f'auto-rescue {service}: "{name}" -- {detail}')
                    _rescue_gave_up.add(h)
                    continue
            log.warning(f'auto-rescue {service}: giving up on "{name}" after {attempts} attempts ({detail}) -- needs manual import')
            record_activity('rescue-gave-up', f'auto-rescue {service}: gave up on "{name}" after {attempts} attempts ({detail}) -- needs manual import')
            _rescue_gave_up.add(h)
            continue
        entry = {
            'hash': h,
            'name': info.get('name'),
            'save_path': info.get('save_path'),
            'label': info.get('label'),
            'last_grab': last_grab,
            'last_import': last_import or None,
        }
        stuck.append(entry)
        if dry_run:
            continue
        scan_path = info.get('save_path') or ''
        if info.get('name'):
            scan_path = os.path.join(scan_path, info.get('name'))
        try:
            cr = requests.post(
                f'{url}/api/v3/command',
                headers={'X-Api-Key': key, 'Content-Type': 'application/json'},
                # 'copy', never 'auto': Auto MOVES the file out of the torrent folder when the *arr has no tracked download for it.
                json={'name': scan_cmd, 'path': scan_path, 'importMode': 'copy', 'downloadClientId': h.upper()},
                timeout=20,
            )
            cr.raise_for_status()
            cmd_id = cr.json().get('id')
            entry['scan_cmd_id'] = cmd_id
            triggered.append(entry)
            _rescue_attempts[h] = attempts + 1
            log.info(f'auto-rescue {service}: fired {scan_cmd} for {info.get("name")} → cmd {cmd_id} (attempt {attempts + 1}/{AUTO_RESCUE_MAX_ATTEMPTS})')
            record_activity('import-rescue', f'auto-rescue {service}: triggered import scan for "{info.get("name")}"')
        except Exception as e:
            log.warning(f'auto-rescue: scan trigger failed for {h[:8]}: {e}')
    # ponytail: only prune hashes we saw in this service's label set
    for stale_h in [k for k in _rescue_attempts if k in torrents
                    and (torrents[k].get('label') or '').lower() in labels
                    and k not in active_hashes]:
        del _rescue_attempts[stale_h]
        _rescue_gave_up.discard(stale_h)
    if not dry_run:
        _save_rescue_state()
    return {
        'ok': True,
        'service': service,
        'dry_run': dry_run,
        'stuck_count': len(stuck),
        'triggered_count': len(triggered),
        'skipped': skipped_reasons,
        'stuck': stuck,
    }

def auto_rescue_scheduler():
    # Runs every 15 minutes. Fires DownloadedMoviesScan/EpisodesScan for
    # any completed labeled torrent that Radarr/Sonarr grabbed but never
    # imported. Silent on the happy path — logs on rescue.
    while True:
        try:
            for svc in ('radarr', 'sonarr'):
                res = _auto_rescue(svc, dry_run=False)
                if res.get('triggered_count'):
                    log.info(f'auto-rescue {svc}: rescued {res["triggered_count"]} stuck imports')
        except Exception as e:
            log.error(f'auto-rescue scheduler failed: {e}')
        time.sleep(900)

@app.route('/auto-rescue', methods=['POST', 'GET'])
def auto_rescue_endpoint():
    service = (request.args.get('service') or 'both').lower()
    dry_run = request.args.get('dry_run', '').lower() in ('1', 'true', 'yes')
    if request.args.get('reset', '').lower() in ('1', 'true', 'yes'):
        _rescue_attempts.clear()
        _rescue_gave_up.clear()
        _save_rescue_state()
        log.info('auto-rescue: retry counters reset')
    if request.args.get('retry_gave_up', '').lower() in ('1', 'true', 'yes') and not dry_run:
        # Items that gave up before the LLM step existed: skip the scans (they already failed) and go straight to it.
        n = len(_rescue_gave_up)
        for h in _rescue_gave_up:
            _rescue_attempts[h] = AUTO_RESCUE_MAX_ATTEMPTS
        _rescue_gave_up.clear()
        _save_rescue_state()
        log.info(f'auto-rescue: {n} given-up item(s) handed to the LLM-checked import')
    if service == 'both':
        return jsonify({
            'ok': True,
            'radarr': _auto_rescue('radarr', dry_run=dry_run),
            'sonarr': _auto_rescue('sonarr', dry_run=dry_run),
        }), 200
    return jsonify(_auto_rescue(service, dry_run=dry_run)), 200

# ── Plex dupe scanner ────────────────────────────────────────────────────────
# Two dupe classes:
#   multi_version — one Plex movie/episode with >1 attached Media entry.
#     Normal cause: an old + new file both exist under the same item.
#     Fix: keep the higher-scoring one, drop the other.
#   merged_metadata — multiple physically different films/episodes that
#     Plex bundled into one library item (the Pinocchio case). Detected
#     by comparing each Media's filename against the parent item title.
#     Fix: NOT automatic; requires user to split in Plex UI.
#
# Read-only for now — reports the list. Add ?apply=1 once we trust it.
def _plex_get(path, params=None, timeout=30):
    if not PLEX_TOKEN:
        raise RuntimeError('no PLEX_TOKEN set')
    # The token goes in a header: a query-string token ends up in the URL that
    # requests puts in its error text, which routes return to the caller.
    try:
        r = requests.get(f'{PLEX_URL}{path}', params=dict(params or {}),
                         headers={'Accept': 'application/json', 'X-Plex-Token': PLEX_TOKEN}, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        msg = str(e).replace(PLEX_TOKEN, '***')
        raise RuntimeError(f'{type(e).__name__}: {msg}') from None

TITLE_TOKEN_RE = re.compile(r'[a-z0-9]+')
FILENAME_YEAR_RE = re.compile(r'(?<![a-z0-9])(19\d{2}|20\d{2})(?![a-z0-9])', re.IGNORECASE)

def _filename_title_tokens(basename):
    stem = basename.rsplit('.', 1)[0]
    m = FILENAME_YEAR_RE.search(stem)
    if m:
        stem = stem[:m.start()]
    return set(TITLE_TOKEN_RE.findall(stem.lower().replace("'", '')))

def _filename_year(basename):
    m = FILENAME_YEAR_RE.search(basename)
    return int(m.group(1)) if m else None

def _year_in_title(text):
    return set(int(y) for y in FILENAME_YEAR_RE.findall(text or ''))

@app.route('/plex-dupe-scan', methods=['GET'])
def plex_dupe_scan():
    if not PLEX_TOKEN:
        return jsonify({'ok': False, 'error': 'no PLEX_TOKEN (add to .env)'}), 400
    try:
        sections = _plex_get('/library/sections').get('MediaContainer', {}).get('Directory') or []
    except Exception as e:
        return jsonify({'ok': False, 'error': f'plex sections fetch failed: {e}'}), 500
    multi_version = []
    merged_metadata = []
    scanned = {'movie': 0, 'show_episodes': 0}
    skipped_libraries = []
    for sec in sections:
        stype = sec.get('type')
        skey = sec.get('key')
        stitle = sec.get('title') or ''
        if stype not in ('movie', 'show'):
            continue
        if stitle.lower() in PLEX_SKIP_LIBRARIES:
            skipped_libraries.append(stitle)
            continue
        if stype == 'movie':
            try:
                items = _plex_get(f'/library/sections/{skey}/all', {'includeGuids': 1}).get('MediaContainer', {}).get('Metadata') or []
            except Exception as e:
                log.warning(f'plex section {skey} fetch failed: {e}')
                continue
            for item in items:
                scanned['movie'] += 1
                media = item.get('Media') or []
                title = item.get('title') or ''
                year = item.get('year')
                title_tokens = set(TITLE_TOKEN_RE.findall(title.lower().replace("'", '')))
                title_tokens -= {'the', 'a', 'an', 'of', 'and'}
                media_summaries = []
                mismatched = []
                for m in media:
                    parts = m.get('Part') or []
                    for p in parts:
                        f = p.get('file') or ''
                        base = os.path.basename(f)
                        media_summaries.append({
                            'media_id': m.get('id'),
                            'part_id': p.get('id'),
                            'file': f,
                            'size_gb': round((p.get('size') or 0) / (1024**3), 2),
                            'resolution': m.get('videoResolution'),
                            'codec': m.get('videoCodec'),
                            'bitrate': m.get('bitrate'),
                            'duration_min': round((m.get('duration') or 0) / 60000, 1),
                        })
                        f_tokens = _filename_title_tokens(base) - {'the', 'a', 'an', 'of', 'and'}
                        f_year = _filename_year(base)
                        if title_tokens and f_tokens:
                            # False positive killers:
                            #   - "Wonder Woman 1984" grabs 1984 as year from title itself
                            #     → skip year_mismatch if f_year appears in parent title text
                            #   - "Dune: Part One" file "Dune (2021)" → file tokens ⊆ title tokens
                            #     means it's the same movie, Plex just has a fuller title
                            title_years = _year_in_title(title)
                            file_is_subset = f_tokens.issubset(title_tokens)
                            overlap = len(title_tokens & f_tokens) / max(1, len(title_tokens))
                            reverse_overlap = len(title_tokens & f_tokens) / max(1, len(f_tokens))
                            year_mismatch = (
                                year and f_year
                                and abs(f_year - year) > 1
                                and f_year not in title_years
                            )
                            # Real mismatch: filename doesn't overlap AND isn't a
                            # subset of title, OR year genuinely disagrees.
                            if year_mismatch or (overlap < 0.5 and reverse_overlap < 0.7 and not file_is_subset):
                                mismatched.append({
                                    'file': base,
                                    'file_year': f_year,
                                    'title_tokens_overlap': round(overlap, 2),
                                    'year_mismatch': bool(year_mismatch),
                                })
                if len(media) > 1:
                    multi_version.append({
                        'library': sec.get('title'),
                        'plex_key': item.get('ratingKey'),
                        'title': title,
                        'year': year,
                        'media_count': len(media),
                        'media': media_summaries,
                    })
                if mismatched:
                    merged_metadata.append({
                        'library': sec.get('title'),
                        'plex_key': item.get('ratingKey'),
                        'title': title,
                        'year': year,
                        'mismatched_files': mismatched,
                        'all_media': media_summaries,
                    })
        elif stype == 'show':
            try:
                shows = _plex_get(f'/library/sections/{skey}/all').get('MediaContainer', {}).get('Metadata') or []
            except Exception as e:
                log.warning(f'plex show section {skey} fetch failed: {e}')
                continue
            for show in shows:
                show_key = show.get('ratingKey')
                try:
                    episodes = _plex_get(f'/library/metadata/{show_key}/allLeaves').get('MediaContainer', {}).get('Metadata') or []
                except Exception as e:
                    log.debug(f'episode fetch for show {show_key} failed: {e}')
                    continue
                for ep in episodes:
                    scanned['show_episodes'] += 1
                    media = ep.get('Media') or []
                    if len(media) > 1:
                        media_summaries = []
                        for m in media:
                            for p in (m.get('Part') or []):
                                media_summaries.append({
                                    'media_id': m.get('id'),
                                    'part_id': p.get('id'),
                                    'file': p.get('file'),
                                    'size_gb': round((p.get('size') or 0) / (1024**3), 2),
                                    'resolution': m.get('videoResolution'),
                                    'codec': m.get('videoCodec'),
                                    'duration_min': round((m.get('duration') or 0) / 60000, 1),
                                })
                        multi_version.append({
                            'library': sec.get('title'),
                            'plex_key': ep.get('ratingKey'),
                            'title': f"{show.get('title')} S{ep.get('parentIndex'):02d}E{ep.get('index'):02d} — {ep.get('title')}",
                            'media_count': len(media),
                            'media': media_summaries,
                        })
    return jsonify({
        'ok': True,
        'scanned': scanned,
        'skipped_libraries': skipped_libraries,
        'counts': {
            'multi_version': len(multi_version),
            'merged_metadata': len(merged_metadata),
        },
        'multi_version': multi_version,
        'merged_metadata': merged_metadata,
    }), 200

# Emergency: strip sonarr/radarr labels from torrents whose save_path
# is inside /data/Media/ (library seeds, not real arr downloads). Used
# to undo an over-eager /relabel-by-plex run that made Sonarr/Radarr
# treat every library seed as a new-download-needing-import.
# Dry-run default. ?apply=1 to actually relabel.
@app.route('/unlabel-library-seeds', methods=['POST', 'GET'])
def unlabel_library_seeds():
    apply = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    new_label = request.args.get('new_label', '')  # default: blank
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'label', 'save_path']],
                'id': 94,
            },
            timeout=30,
        )
        resp.raise_for_status()
        torrents = resp.json().get('result') or {}
    except Exception as e:
        return jsonify({'ok': False, 'error': f'deluge fetch failed: {e}'}), 500
    targets = []
    for h, info in torrents.items():
        label = (info.get('label') or '').lower()
        if label not in ('sonarr', 'radarr'):
            continue
        save_path = info.get('save_path') or ''
        # Library seeds live under /data/Media/*, real arr grabs land in
        # /data/Downloads/Complete/. Anything not in Downloads is a
        # library seed we shouldn't have labeled.
        if save_path.startswith('/data/Downloads/'):
            continue
        entry = {
            'hash': h,
            'name': info.get('name'),
            'save_path': save_path,
            'old_label': label,
            'new_label': new_label or '(blank)',
        }
        if apply:
            try:
                set_torrent_label(h, new_label)
                entry['result'] = 'relabeled'
            except Exception as e:
                entry['result'] = f'FAILED: {e}'
        targets.append(entry)
    return jsonify({
        'ok': True,
        'apply': apply,
        'count': len(targets),
        'targets': targets,
    }), 200

# Cross-reference unlabeled Deluge torrents against Plex's library.
# Any torrent whose file basename appears in Plex gets the appropriate
# label (radarr for movies, sonarr for TV). Anything unmatched goes on
# the review list — that's the "how did this get here" bucket.
# Dry-run by default; ?apply=1 to actually relabel.
@app.route('/relabel-by-plex', methods=['GET', 'POST'])
def relabel_by_plex():
    if not PLEX_TOKEN:
        return jsonify({'ok': False, 'error': 'no PLEX_TOKEN'}), 400
    apply = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    # Build basename → label map from Plex. Track collisions (same
    # basename appearing in both movie and TV libraries) so we can
    # punt them to the review bucket instead of guessing.
    plex_basenames = {}  # basename → 'radarr' | 'sonarr'
    plex_basename_collisions = set()
    try:
        sections = _plex_get('/library/sections').get('MediaContainer', {}).get('Directory') or []
    except Exception as e:
        return jsonify({'ok': False, 'error': f'plex sections fetch failed: {e}'}), 500
    for sec in sections:
        stype = sec.get('type')
        skey = sec.get('key')
        stitle = sec.get('title') or ''
        if stype not in ('movie', 'show'):
            continue
        if stitle.lower() in PLEX_SKIP_LIBRARIES:
            continue
        target_label = 'radarr' if stype == 'movie' else 'sonarr'
        try:
            if stype == 'movie':
                items = _plex_get(f'/library/sections/{skey}/all').get('MediaContainer', {}).get('Metadata') or []
                for item in items:
                    for m in (item.get('Media') or []):
                        for p in (m.get('Part') or []):
                            fname = os.path.basename(p.get('file') or '')
                            if not fname:
                                continue
                            prev = plex_basenames.get(fname)
                            if prev and prev != target_label:
                                plex_basename_collisions.add(fname)
                            plex_basenames[fname] = target_label
            else:
                shows = _plex_get(f'/library/sections/{skey}/all').get('MediaContainer', {}).get('Metadata') or []
                for show in shows:
                    show_key = show.get('ratingKey')
                    try:
                        eps = _plex_get(f'/library/metadata/{show_key}/allLeaves').get('MediaContainer', {}).get('Metadata') or []
                    except Exception:
                        continue
                    for ep in eps:
                        for m in (ep.get('Media') or []):
                            for p in (m.get('Part') or []):
                                fname = os.path.basename(p.get('file') or '')
                                if fname:
                                    plex_basenames[fname] = target_label
        except Exception as e:
            log.warning(f'relabel-by-plex: section {skey} fetch failed: {e}')
            continue
    # Now walk unlabeled Deluge torrents
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'label', 'save_path', 'files']],
                'id': 92,
            },
            timeout=30,
        )
        resp.raise_for_status()
        torrents = resp.json().get('result') or {}
    except Exception as e:
        return jsonify({'ok': False, 'error': f'deluge fetch failed: {e}'}), 500
    plan = {'radarr': [], 'sonarr': [], 'review': []}
    for h, info in torrents.items():
        if (info.get('label') or '').strip():
            continue
        tname = info.get('name') or ''
        # Try matching by torrent name (single-file case) and each file's basename
        candidates = [tname] + [
            os.path.basename(f.get('path') if isinstance(f, dict) else str(f))
            for f in (info.get('files') or [])
        ]
        matched_label = None
        matched_via = None
        collision = False
        for cand in candidates:
            if cand in plex_basename_collisions:
                collision = True
                matched_via = cand
                break
            if cand in plex_basenames:
                matched_label = plex_basenames[cand]
                matched_via = cand
                break
        entry = {
            'hash': h,
            'name': tname,
            'save_path': info.get('save_path'),
            'matched_via': matched_via,
        }
        if collision:
            entry['reason'] = 'basename collides between movie + TV libraries'
            plan['review'].append(entry)
        elif matched_label:
            entry['label'] = matched_label
            if apply:
                try:
                    set_torrent_label(h, matched_label)
                    entry['result'] = f'labeled {matched_label}'
                except Exception as e:
                    entry['result'] = f'FAILED: {e}'
            plan[matched_label].append(entry)
        else:
            plan['review'].append(entry)
    return jsonify({
        'ok': True,
        'apply': apply,
        'counts': {k: len(v) for k, v in plan.items()},
        'plex_basename_index_size': len(plex_basenames),
        'plan': plan,
    }), 200

# Manage the /plex-dupe-fix keep-list without rebuilding the container.
# GET  /plex-dupe-keep                    → list all keeps (env + file)
# POST /plex-dupe-keep {plex_key,title,reason}  → append
# DELETE /plex-dupe-keep?plex_key=X       → remove
@app.route('/plex-dupe-keep', methods=['GET', 'POST', 'DELETE'])
def plex_dupe_keep_manage():
    # Load current file entries
    entries = []
    if os.path.exists(PLEX_DUPE_KEEP_PATH):
        try:
            with open(PLEX_DUPE_KEEP_PATH) as f:
                entries = (_json.load(f).get('entries') or [])
        except Exception as e:
            return jsonify({'ok': False, 'error': f'read failed: {e}'}), 500
    if request.method == 'GET':
        return jsonify({
            'ok': True,
            'env_seed': sorted(PLEX_DUPE_KEEP),
            'file_entries': entries,
            'effective': sorted(_load_plex_dupe_keep()),
        }), 200
    if request.method == 'POST':
        body = request.get_json(force=True, silent=True) or {}
        plex_key = str(body.get('plex_key') or '').strip()
        if not plex_key:
            return jsonify({'ok': False, 'error': 'plex_key required'}), 400
        # Idempotent: replace if already present
        entries = [e for e in entries if str(e.get('plex_key')) != plex_key]
        entries.append({
            'plex_key': plex_key,
            'title': body.get('title') or '',
            'reason': body.get('reason') or '',
            'added': time.strftime('%Y-%m-%d'),
        })
        try:
            _save_plex_dupe_keep(entries)
        except Exception as e:
            return jsonify({'ok': False, 'error': f'save failed: {e}'}), 500
        return jsonify({'ok': True, 'entries': entries}), 200
    # DELETE
    plex_key = str(request.args.get('plex_key') or '').strip()
    if not plex_key:
        return jsonify({'ok': False, 'error': 'plex_key query param required'}), 400
    before = len(entries)
    entries = [e for e in entries if str(e.get('plex_key')) != plex_key]
    if len(entries) == before:
        return jsonify({'ok': True, 'removed': False, 'note': 'not in file (may be in env seed)'}), 200
    try:
        _save_plex_dupe_keep(entries)
    except Exception as e:
        return jsonify({'ok': False, 'error': f'save failed: {e}'}), 500
    return jsonify({'ok': True, 'removed': True, 'entries': entries}), 200

# Move a set of torrents' storage locations via Deluge — used for
# one-off cleanups where scene packs landed in the wrong show folder.
# Body: {"moves":[{"hash":"…","dest":"/data/Media/TV Shows/Whatever"}]}
# Pauses each torrent before moving to avoid the "queued/rechecking
# refuses move_storage" edge case, then resumes.
@app.route('/torrent-move', methods=['POST'])
def torrent_move():
    body = request.get_json(silent=True) or {}
    moves = body.get('moves') or []
    if not moves:
        return jsonify({'ok': False, 'error': 'body must be {"moves":[{hash,dest}]}'}), 400
    try:
        deluge_login()
    except Exception as e:
        return jsonify({'ok': False, 'error': f'deluge login failed: {e}'}), 500
    results = []
    for i, m in enumerate(moves):
        h = (m.get('hash') or '').lower()
        dest = m.get('dest')
        entry = {'hash': h, 'dest': dest}
        if not h or not dest:
            entry['result'] = 'missing hash or dest'
            results.append(entry)
            continue
        if is_library_path(dest):
            log.warning(f'library-move-refused: /torrent-move {h} -> {dest} is inside the Plex library')
            entry['result'] = 'library-move-refused'
            results.append(entry)
            continue
        try:
            # Pause
            session.post(
                f'{DELUGE_URL}/json',
                json={'method': 'core.pause_torrent', 'params': [[h]], 'id': 100 + i * 4},
                timeout=15,
            ).raise_for_status()
            # Move storage
            mr = session.post(
                f'{DELUGE_URL}/json',
                json={'method': 'core.move_storage', 'params': [[h], dest], 'id': 101 + i * 4},
                timeout=60,
            )
            mr.raise_for_status()
            move_result = mr.json()
            if move_result.get('error'):
                entry['result'] = f'move_storage error: {move_result.get("error")}'
                # try to resume anyway
                session.post(
                    f'{DELUGE_URL}/json',
                    json={'method': 'core.resume_torrent', 'params': [[h]], 'id': 102 + i * 4},
                    timeout=15,
                )
                results.append(entry)
                continue
            # Resume
            session.post(
                f'{DELUGE_URL}/json',
                json={'method': 'core.resume_torrent', 'params': [[h]], 'id': 103 + i * 4},
                timeout=15,
            ).raise_for_status()
            entry['result'] = 'moved + resumed'
        except Exception as e:
            entry['result'] = f'FAILED: {e}'
        results.append(entry)
    return jsonify({'ok': True, 'results': results}), 200

# Act on Plex dupes surfaced by /plex-dupe-scan. Uses the same
# supersede-and-move flow as post-import: lower-quality file's torrent
# gets relabeled `superseded` and moved to SEEDING_DIR so Plex loses
# sight of it and cleanup_superseded takes it out after SEED_DAYS.
# Dry-run default. ?apply=1 executes.
def _torrents_with_basename(torrents, filepath):
    """Hashes of torrents holding a file with this basename (any folder)."""
    base = os.path.basename((filepath or '').rstrip('/'))
    hits = set()
    if not base:
        return hits
    for h, info in torrents.items():
        if (info.get('name') or '') == base:
            hits.add(h)
            continue
        for f in (info.get('files') or []):
            p = f.get('path') if isinstance(f, dict) else str(f)
            if p and os.path.basename(p) == base:
                hits.add(h)
                break
    return hits


def _plex_file_on_disk(plex_path):
    """True when a Plex-listed file exists as a regular file in this container's view."""
    return bool(plex_path) and os.path.isfile(_translate_plex_path(plex_path))


# ── Leftover Plex versions ───────────────────────────────────────────────────
# A Plex scan marks a deleted file's version unavailable but never removes it (only emptying the trash does, and
# auto-empty stays off: an offload or share hiccup would empty offloaded titles). Plex's direct-play decision still
# picks the bigger missing version and refuses the real part ("Denying access due to session lacking permission
# to direct play part N"), so the client buffers forever (2026-12-12: 44 items, most after x265 swaps). Removing
# one version needs Plex's allowMediaDeletion pref, which stays off: it is turned on only around the removals,
# under a lock, and put back after (a marker file turns it back off if the process died in between). With the pref
# on, a version's removal also deletes its files, so a version is removed only when Plex and this container both
# see every one of its files gone, the share is there, and another version of the item is fully present. An
# offloaded file is a link into tierfs, which counts as there even when tierfs is down.
PLEX_STALE_REMOVE = os.environ.get('PLEX_STALE_REMOVE', '1').strip().lower() not in ('0', 'false', 'no', 'off')
PLEX_STALE_DELAY_S = float(os.environ.get('PLEX_STALE_DELAY_S', 1200))
PLEX_MEDIA_DELETION_MARK = os.environ.get('PLEX_MEDIA_DELETION_MARK', '/data/plex_media_deletion_on')
_plex_stale_lock = threading.Lock()
_plex_stale_timer = None
_plex_stale_timer_lock = threading.Lock()


def _plex_send(method, path, params=None, timeout=30):
    if not PLEX_TOKEN:
        raise RuntimeError('no PLEX_TOKEN set')
    try:
        r = requests.request(method, f'{PLEX_URL}{path}', params=dict(params or {}),
                             headers={'Accept': 'application/json', 'X-Plex-Token': PLEX_TOKEN}, timeout=timeout)
        r.raise_for_status()
    except Exception as e:
        msg = str(e).replace(PLEX_TOKEN, '***')
        raise RuntimeError(f'{type(e).__name__}: {msg}') from None


def _plex_media_deletion_on():
    for st in _plex_get('/:/prefs').get('MediaContainer', {}).get('Setting') or []:
        if st.get('id') == 'allowMediaDeletion':
            return str(st.get('value')).strip().lower() in ('1', 'true')
    raise RuntimeError('allowMediaDeletion not in the prefs')


def _plex_set_media_deletion(on):
    if on:
        with open(PLEX_MEDIA_DELETION_MARK, 'w') as f:
            f.write(datetime.now().isoformat(timespec='seconds'))
    _plex_send('PUT', '/:/prefs', {'allowMediaDeletion': 1 if on else 0})
    if not on:
        try:
            os.remove(PLEX_MEDIA_DELETION_MARK)
        except FileNotFoundError:
            pass


def _gone_for_sure(plex_path):
    """Nothing at the path in this container's view, not even a dangling link, and its folder or the one above
    it is there (the share is mounted)."""
    local = _translate_plex_path(plex_path) if plex_path else ''
    if not local or os.path.lexists(local):
        return False
    folder = os.path.dirname(local)
    return os.path.isdir(folder) or os.path.isdir(os.path.dirname(folder))


def _stale_versions(plex_key):
    """[(media id, its Plex paths)] of the item's versions whose files are all gone, when another version's files
    are all present; Plex's live file check (checkFiles) and this container must agree on both."""
    md = _plex_get(f'/library/metadata/{plex_key}', {'checkFiles': 1}).get('MediaContainer', {}).get('Metadata') or []
    versions = [(str(m.get('id')), [(p.get('file') or '', p.get('exists')) for p in m.get('Part') or []])
                for m in (md[0].get('Media') or [] if md else [])]
    yes, no = (lambda e: e in (True, '1')), (lambda e: e is not None and e in (False, '0'))
    present = any(parts and all(yes(e) and _plex_file_on_disk(f) for f, e in parts) for _, parts in versions)
    gone = [(mid, [f for f, _ in parts]) for mid, parts in versions
            if mid != 'None' and parts and all(no(e) and _gone_for_sure(f) for f, e in parts)]
    return gone if present else []


def plex_remove_stale_versions(plex_keys):
    """Remove the items' leftover versions (_stale_versions). {plex_key: result}."""
    out = {}
    if not PLEX_STALE_REMOVE:
        return out
    with _plex_stale_lock:
        if os.path.exists(PLEX_MEDIA_DELETION_MARK):
            try:   # a run died with the pref on
                _plex_set_media_deletion(False)
                log.warning('[plex-stale] allowMediaDeletion was left on by an earlier run; turned it off')
            except Exception as e:  # noqa: BLE001
                log.error(f'[plex-stale] allowMediaDeletion may still be on: {e}')
                return out
        todo = {}
        for k in dict.fromkeys(str(k) for k in plex_keys or ()):
            try:
                gone = _stale_versions(k)
            except Exception as e:  # noqa: BLE001
                out[k] = f'skipped: Plex read failed ({type(e).__name__})'
                continue
            if not gone:
                out[k] = 'skipped: no missing version with a present one beside it'
                continue
            todo[k] = gone
        if not todo:
            return out
        playing = stream_guard()
        try:
            turned_on = not _plex_media_deletion_on()
            if turned_on:
                _plex_set_media_deletion(True)
        except Exception as e:  # noqa: BLE001
            for k in todo:
                out[k] = f'failed: allowMediaDeletion not set ({type(e).__name__})'
            if os.path.exists(PLEX_MEDIA_DELETION_MARK):
                try:
                    _plex_set_media_deletion(False)
                except Exception:  # noqa: BLE001
                    pass
            return out
        try:
            for k, gone in todo.items():
                done, notes = 0, []
                for mid, files in gone:
                    # Again right before the removal: with the pref on, a file back on disk would go with it.
                    if any(playing(f) for f in files) or not all(_gone_for_sure(f) for f in files):
                        notes.append(f'{mid} skipped (playing or back on disk)')
                        continue
                    try:
                        _plex_send('DELETE', f'/library/metadata/{k}/media/{mid}')
                        done += 1
                    except Exception as e:  # noqa: BLE001
                        notes.append(f'{mid} failed ({type(e).__name__})')
                out[k] = f'removed {done}' + (f'; {"; ".join(notes)}' if notes else '')
        finally:
            if turned_on:
                try:
                    _plex_set_media_deletion(False)
                except Exception as e:  # noqa: BLE001
                    log.error(f'[plex-stale] could not turn allowMediaDeletion back off: {e}')
                    record_activity('plex-stale', 'allowMediaDeletion could not be turned back off; next run retries')
    removed = sum(int(m.group(1)) for m in (re.match(r'removed (\d+)', v) for v in out.values()) if m)
    if removed:
        log.info(f'[plex-stale] removed {removed} leftover version(s) from {len(todo)} item(s)')
        record_activity('plex-stale', f'removed {removed} leftover Plex version(s) whose files were gone')
    return out


def plex_stale_sweep():
    """Find items Plex lists with a missing version beside a present one (the dupe scan), then remove the missing
    versions. {plex_key: result}; {} when off or nothing qualifies."""
    if not PLEX_STALE_REMOVE or not PLEX_TOKEN:
        return {}
    with app.app_context():   # a Flask route: its jsonify needs a context off the request thread
        res = plex_dupe_scan()
        scan = (res[0] if isinstance(res, tuple) else res).get_json() or {}
    if not scan.get('ok'):
        log.warning('[plex-stale] scan failed; nothing removed')
        return {}
    keys = []
    for entry in scan.get('multi_version') or []:
        files = [m.get('file') for m in entry.get('media') or [] if m.get('file')]
        if any(_gone_for_sure(f) for f in files) and any(_plex_file_on_disk(f) for f in files):
            keys.append(str(entry.get('plex_key') or ''))
    return plex_remove_stale_versions([k for k in keys if k]) if keys else {}


def _plex_stale_sweep_safe():
    global _plex_stale_timer
    with _plex_stale_timer_lock:
        _plex_stale_timer = None
    try:
        plex_stale_sweep()
    except Exception as e:  # noqa: BLE001
        log.warning(f'[plex-stale] sweep crashed: {type(e).__name__}: {e}')


def schedule_plex_stale_sweep():
    """After an upgrade import: one sweep PLEX_STALE_DELAY_S after the last one (Plex scans the new file first)."""
    global _plex_stale_timer
    if not PLEX_STALE_REMOVE:
        return
    with _plex_stale_timer_lock:
        if _plex_stale_timer is not None:
            _plex_stale_timer.cancel()
        _plex_stale_timer = threading.Timer(PLEX_STALE_DELAY_S, _plex_stale_sweep_safe)
        _plex_stale_timer.daemon = True
        _plex_stale_timer.start()


def _same_physical_file(a, b):
    """True when two paths are one file (same real path, or the same inode with a
    single link, i.e. two views of one file). Separate hardlinks are not the same."""
    if not a or not b:
        return False
    try:
        if os.path.realpath(a) == os.path.realpath(b):
            return True
        if os.path.exists(b) and os.path.samefile(a, b):
            return os.stat(a).st_nlink == 1
    except OSError:
        return True  # can't tell: treat as the keeper and don't delete
    return False


def _torrent_path_hits(torrents, filepath):
    """Hashes whose save_path+file (or a file's relative path as a suffix) matches
    filepath: pass 1 of _find_torrent_by_filepath, every hit instead of the first."""
    target = (filepath or '').rstrip('/')
    hits = []
    if not target:
        return hits
    for h, info in torrents.items():
        save_path = (info.get('save_path') or '').rstrip('/')
        name = info.get('name') or ''
        if name and save_path and f'{save_path}/{name}' == target:
            hits.append(h)
            continue
        for f in (info.get('files') or []):
            p = f.get('path') if isinstance(f, dict) else str(f)
            if not p:
                continue
            full = f'{save_path}/{p}' if save_path else p
            if full == target or target.endswith('/' + p):
                hits.append(h)
                break
    return hits


def _find_torrent_by_filepath(torrents, filepath):
    """Find the Deluge torrent seeding a specific file.

    Two-pass match to avoid the "S01E01.mkv in two different shows"
    ambiguity that basename-only matching had:
      1. Full-path suffix match against the torrent's save_path + file path
         (or save_path + name for single-file torrents). Deterministic.
      2. Basename-only fallback, but only when exactly one candidate exists.
         Multiple basename matches → return None (unsafe to guess)."""
    if not filepath:
        return None, None
    target_norm = filepath.rstrip('/')
    target_base = os.path.basename(target_norm)
    basename_hits = []
    for h, info in torrents.items():
        save_path = (info.get('save_path') or '').rstrip('/')
        # Single-file torrents
        name = info.get('name') or ''
        if name and save_path:
            full = f'{save_path}/{name}'
            if full == target_norm or target_norm.endswith('/' + name) and target_norm == full:
                return h, info
        if name == target_base:
            basename_hits.append((h, info))
        # Multi-file torrents
        for f in (info.get('files') or []):
            p = f.get('path') if isinstance(f, dict) else str(f)
            if not p:
                continue
            full = f'{save_path}/{p}' if save_path else p
            if full == target_norm or target_norm.endswith('/' + p):
                return h, info
            if os.path.basename(p) == target_base:
                basename_hits.append((h, info))
                break
    unique_hashes = {h for h, _ in basename_hits}
    if len(unique_hashes) == 1:
        return basename_hits[0]
    return None, None


# Check before the duplicate cleanup removes a copy (the owner 11-15: have the model confirm correct matches).
# Code guards (llm_decide.dupe_conflict: episodes, years, edition tags, running times) keep both files in every
# mode. Then the model (kind dupe_confirm, free layers only) is asked whether the two files are the same media:
# LLM_DUPE_CONFIRM = off | shadow (default: ask and log, change nothing) | enforce (remove a copy only on a
# confident "same"; pending, unsure, different or no answer keeps both). The kind's mode caps it (LLM_MODE_DUPE_CONFIRM,
# else LLM_DECISIONS): off there is off here, shadow there keeps this at shadow. It is asked on apply runs, on the daily run and with ?llm=1, at most
# LLM_DUPE_CONFIRM_MAX new questions a run (default 40; cached answers are free and last 30 days).
LLM_DUPE_CONFIRM_MAX_DEFAULT = 40


def _dupe_confirm_mode():
    own = (os.environ.get('LLM_DUPE_CONFIRM') or 'shadow').strip().lower()
    if own not in ('off', 'shadow', 'enforce'):
        own = 'shadow'
    top = _llm_mode('dupe_confirm')
    if top == 'off' or own == 'off':
        return 'off'
    return 'enforce' if own == 'enforce' and top == 'enforce' else 'shadow'


def _dupe_confirm_max():
    try:
        return max(0, int(os.environ.get('LLM_DUPE_CONFIRM_MAX') or LLM_DUPE_CONFIRM_MAX_DEFAULT))
    except ValueError:
        return LLM_DUPE_CONFIRM_MAX_DEFAULT


def _dupe_facts(entry, keeper, loser):
    """dupe_confirm facts: file names (no folders), quality and running time of the keeper and the other copy."""
    facts = {'media_type': 'movie' if 'year' in entry else 'episode', 'title': entry.get('title')}
    if 'year' in entry:
        facts['year'] = entry.get('year')
    for side, m in (('keeper', keeper), ('loser', loser)):
        facts[f'{side}_file'] = os.path.basename(m.get('file') or '')
        for k in ('resolution', 'codec', 'size_gb', 'duration_min'):
            facts[f'{side}_{k}'] = m.get(k)
    return facts


# Pairs a check kept, or (in shadow) the model doubted, listed in the report so the owner can look at each one
# ("never keeping dupes of the exact same media": a kept pair is not left quietly). Capped per run.
DUPE_REVIEW_MAX = 200


def _dupe_review(state, entry, keeper, loser, why):
    if len(state['review']) < DUPE_REVIEW_MAX:
        state['review'].append({'title': entry.get('title'), 'keep': os.path.basename(keeper.get('file') or ''),
                                'other': os.path.basename(loser.get('file') or ''), 'why': why})


def _dupe_check(entry, keeper, loser, state):
    """(keep_reason, check_info) for one copy the cleanup would remove. keep_reason is None when it may go."""
    counts = state['counts']
    facts = _dupe_facts(entry, keeper, loser)
    if llm_decide is not None:
        conflict = llm_decide.dupe_conflict(facts)
        if conflict:
            counts['rule_kept'] += 1
            counts['rules'][conflict[0]] = counts['rules'].get(conflict[0], 0) + 1
            _dupe_review(state, entry, keeper, loser, conflict[0])
            return f'kept: {conflict[1]} (not the same media)', {'rule': conflict[0]}
    mode = state['mode']
    if mode == 'off':
        return None, None
    if not state['ask']:
        return None, {'model': 'not asked (dry run: add llm=1)'}
    if state['asked'] >= state['max'] or llm_advisor is None:
        counts['not_asked'] += 1
        why = 'per-run cap reached' if llm_advisor is not None else 'advisor not loaded'
        return (f'kept: model check not asked ({why}), next run' if mode == 'enforce' else None), \
            {'model': f'not asked ({why})'}
    info = {}
    rules = 'same' if mode == 'shadow' else 'unsure'
    try:
        action = llm_advisor.advise('dupe_confirm', facts, rules, mode=mode, record=_llm_record, info=info)
    except Exception as e:  # noqa: BLE001
        log.warning(f'[llm] dupe_confirm failed: {e}')
        action = rules
    if info.get('layer') != 'cache':
        state['asked'] += 1
    raw = info.get('llm_action')
    check = {'model': raw or ('pending' if info.get('pending') else 'no answer'), 'layer': info.get('layer'),
             'mode': mode}
    if info.get('pending'):
        counts['pending'] += 1
    elif raw == 'same':
        counts['model_same'] += 1
    elif raw in ('different', 'unsure'):
        counts[f'model_{raw}'] += 1
    elif raw:
        counts['model_other'] += 1
    if raw and raw != 'same':
        _dupe_review(state, entry, keeper, loser, f'model {raw} ({mode})')
    if mode == 'enforce' and action != 'same':
        counts['model_kept'] += 1
        why = 'pending, next run' if info.get('pending') else f'says {raw}' if raw else 'no answer, next run'
        return f'kept: model check {why}', check
    return None, check


def _dupe_arr_tracked(local, cache):
    """Why a copy the cleanup would delete stays, when Sonarr or Radarr holds it as the file for that
    episode or movie (deleting it would leave the *arr pointing at nothing, and it would grab the
    release again). None when no *arr holds it. Fails closed: an *arr API error keeps the file."""
    try:
        who = _arr_tracker_of(local, cache)
    except Exception as e:  # noqa: BLE001
        return f'skipped: could not ask Sonarr/Radarr whether they track this copy ({type(e).__name__}), next run'
    if who:
        return f'skipped: {who} tracks this copy as its file; import the kept copy in {who} first'
    return None


@app.route('/plex-dupe-fix', methods=['POST', 'GET'])
def plex_dupe_fix():
    if not PLEX_TOKEN:
        return jsonify({'ok': False, 'error': 'no PLEX_TOKEN'}), 400
    apply = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    playing = None                   # stream guard, read from Plex once on the first delete
    check_state = {
        'mode': _dupe_confirm_mode(),
        'ask': apply or request.args.get('llm', '').lower() in ('1', 'true', 'yes'),
        'asked': 0,
        'max': _dupe_confirm_max(),
        'counts': {'rule_kept': 0, 'rules': {}, 'model_same': 0, 'model_different': 0, 'model_unsure': 0,
                   'model_other': 0, 'model_kept': 0, 'pending': 0, 'not_asked': 0},
        'review': [],
    }
    arr_cache = {}
    # Reuse the scan output rather than duplicating the walk.
    # Flask views return (response, status) tuples — unpack first.
    try:
        scan_result = plex_dupe_scan()
        scan_resp = scan_result[0] if isinstance(scan_result, tuple) else scan_result
        scan = scan_resp.get_json()
    except Exception as e:
        return jsonify({'ok': False, 'error': f'scan failed: {e}'}), 500
    if not scan or not scan.get('ok'):
        return jsonify({'ok': False, 'error': 'scan returned no data'}), 500
    try:
        deluge_login()
        ensure_label_exists()
        dresp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'label', 'save_path', 'files', 'progress', 'seeding_time']],
                'id': 91,
            },
            timeout=30,
        )
        dresp.raise_for_status()
        torrents = dresp.json().get('result') or {}
    except Exception as e:
        return jsonify({'ok': False, 'error': f'deluge fetch failed: {e}'}), 500
    plan = {
        'quality_upgrade': [],
        'wrong_show_attach': [],
        'same_file_ghost': [],
        'stale_entry': [],
        'kept_by_allowlist': [],
        'unknown': [],
    }
    keep_keys = _load_plex_dupe_keep()
    for entry in scan.get('multi_version') or []:
        plex_key = str(entry.get('plex_key') or '')
        if plex_key in keep_keys:
            plan['kept_by_allowlist'].append({
                'plex_key': plex_key, 'title': entry.get('title'),
            })
            continue
        media_list = entry.get('media') or []
        if len(media_list) < 2:
            continue
        # Plex can list the same file twice (a ghost entry). Only an identical
        # full path is a ghost; the same filename in two folders is two real
        # copies and goes through the quality-upgrade path below. Duplicate
        # paths are collapsed first so a "loser" can never be the keeper's own
        # file.
        unique_media, seen_paths = [], set()
        for m in media_list:
            f = m.get('file') or ''
            key = os.path.normpath(f) if f else ('', id(m))
            if key in seen_paths:
                continue
            seen_paths.add(key)
            unique_media.append(m)
        if len(unique_media) == 1:
            plan['same_file_ghost'].append({
                'plex_key': plex_key,
                'title': entry.get('title'),
                'file': os.path.basename(unique_media[0].get('file') or ''),
                'action': 'Plex → item → ⋯ → Refresh Metadata',
            })
            continue
        # Rank only copies that are on disk. Plex keeps listing a file the arr
        # already replaced until its trash is emptied; if that ghost won the
        # ranking, the real file would be the one deleted. With fewer than two
        # real copies there is nothing to remove.
        on_disk = [(m, _plex_file_on_disk(m.get('file'))) for m in unique_media]
        present = [m for m, ok in on_disk if ok]
        if len(present) < 2:
            plan['stale_entry'].append({
                'plex_key': plex_key,
                'title': entry.get('title'),
                'on_disk': [os.path.basename(m.get('file') or '') for m in present],
                'missing': [os.path.basename(m.get('file') or '') for m, ok in on_disk if not ok],
                'action': (('the leftover sweep removes the missing copy from Plex' if PLEX_STALE_REMOVE
                            else 'nothing to delete; Plex → Settings → Empty Trash drops the missing copy')
                           if present else 'no copy found on disk (path map miss?)'),
            })
            continue
        media_list = present
        # Score each Media: (HEVC, resolution_rank, size_gb). Higher wins. The owner always keeps HEVC over any
        # other codec, even a higher-resolution one.
        res_rank = {'4k': 4, '2160': 4, '1080': 3, '720': 2, '576': 1, '480': 1, None: 0}
        def score(m):
            return (_is_hevc(m.get('codec')),
                    res_rank.get(str(m.get('resolution') or '').lower(), 0),
                    m.get('size_gb') or 0)
        # Determine title-token overlap for each Media vs parent
        parent_title_tokens = set(TITLE_TOKEN_RE.findall((entry.get('title') or '').lower().replace("'", '')))
        parent_title_tokens -= {'the', 'a', 'an', 'of', 'and', 's01e01', 'episode'}
        def matches_parent(m):
            base = os.path.basename(m.get('file') or '')
            f_tokens = _filename_title_tokens(base) - {'the', 'a', 'an', 'of', 'and'}
            if not parent_title_tokens or not f_tokens:
                return True
            overlap = len(parent_title_tokens & f_tokens) / max(1, len(parent_title_tokens))
            reverse = len(parent_title_tokens & f_tokens) / max(1, len(f_tokens))
            return overlap >= 0.3 or reverse >= 0.5
        good = [m for m in media_list if matches_parent(m)]
        bad = [m for m in media_list if not matches_parent(m)]
        if bad and good:
            # Wrong-show attach: the "bad" Media entries don't belong here.
            # Filesystem move required (into their real show folder), not
            # into Just4Seeding — so we surface manual instructions.
            plan['wrong_show_attach'].append({
                'plex_key': plex_key,
                'title': entry.get('title'),
                'keep_files': [os.path.basename(m.get('file') or '') for m in good],
                'detach_files': [
                    {
                        'file': m.get('file'),
                        'basename': os.path.basename(m.get('file') or ''),
                        'media_id': m.get('media_id'),
                        'size_gb': m.get('size_gb'),
                    } for m in bad
                ],
                'action': 'move each detach_file to its correct show folder, then trigger Plex library scan',
            })
            continue
        # Quality upgrade case: all Media match parent, delete lower quality
        sorted_media = sorted(media_list, key=score, reverse=True)
        keeper = sorted_media[0]
        losers = sorted_media[1:]
        keeper_file = keeper.get('file') or ''
        keeper_base = os.path.basename(keeper_file)
        upgrade_actions = []
        for loser in losers:
            fpath = loser.get('file') or ''
            ambiguous = False
            if keeper_base and os.path.basename(fpath) == keeper_base:
                # Same filename as the keeper: a basename or short-suffix hit
                # could be the keeper's own torrent. Only a torrent that matches
                # this path and not the keeper's counts; if some torrent holds
                # the name but none tells the two apart, leave it for a human.
                only = [x for x in _torrent_path_hits(torrents, fpath)
                        if x not in set(_torrent_path_hits(torrents, keeper_file))]
                if len(set(only)) == 1:
                    h, tinfo = only[0], torrents[only[0]]
                else:
                    h, tinfo = None, None
                    ambiguous = bool(only) or bool(_torrents_with_basename(torrents, fpath))
            else:
                h, tinfo = _find_torrent_by_filepath(torrents, fpath)
            action = {
                'file': fpath,
                'basename': os.path.basename(fpath),
                'size_gb': loser.get('size_gb'),
                'resolution': loser.get('resolution'),
                'media_id': loser.get('media_id'),
                'torrent_hash': h,
                'torrent_name': tinfo.get('name') if tinfo else None,
                'torrent_label': tinfo.get('label') if tinfo else None,
            }
            keep_reason = None
            if not ambiguous:
                keep_reason, check = _dupe_check(entry, keeper, loser, check_state)
                if check:
                    action['check'] = check
            if ambiguous:
                action['result'] = ('skipped: a torrent seeds a file with this name but not this path; '
                                    'check by hand')
            elif keep_reason:
                action['result'] = keep_reason
            elif apply and (playing := playing or stream_guard())(fpath):
                action['result'] = 'skipped: playing now; next run'
            elif apply:
                try:
                    if not _plex_file_on_disk(keeper_file):
                        # Checked again right before acting: never remove a
                        # copy while the one being kept is missing.
                        action['result'] = 'skipped: keeper not on disk'
                    elif h and tinfo:
                        supersede_torrent(h)
                        action['result'] = f'torrent superseded + moved to {SEEDING_DIR}'
                    else:
                        # No torrent seeding it — delete the physical file.
                        # Plex loses it on next library scan. Path is
                        # translated from Plex's container view to
                        # arr-webhook's mounted view.
                        local = _translate_plex_path(fpath)
                        action['local_path'] = local
                        if not os.path.exists(local):
                            action['result'] = f'file not found at {local} (path map miss?)'
                        elif _same_physical_file(local, _translate_plex_path(keeper.get('file') or '')):
                            action['result'] = 'skipped: same file on disk as the keeper'
                        elif (tracked := _dupe_arr_tracked(local, arr_cache)):
                            action['result'] = tracked
                        else:
                            try:
                                os.remove(local)
                                action['result'] = f'deleted {local}'
                            except PermissionError:
                                action['result'] = f'PERMISSION DENIED at {local} — mount may be ro'
                            except Exception as e:
                                action['result'] = f'delete failed: {e}'
                except Exception as e:
                    action['result'] = f'FAILED: {e}'
            upgrade_actions.append(action)
        plan['quality_upgrade'].append({
            'plex_key': plex_key,
            'title': entry.get('title'),
            'keep': {
                'file': os.path.basename(keeper.get('file') or ''),
                'size_gb': keeper.get('size_gb'),
                'resolution': keeper.get('resolution'),
                'codec': keeper.get('codec'),
            },
            'supersede': upgrade_actions,
        })
    return jsonify({
        'ok': True,
        'apply': apply,
        'counts': {k: len(v) for k, v in plan.items()},
        'checks': dict(check_state['counts'], mode=check_state['mode'], asked=check_state['asked'],
                       review=check_state['review']),
        'plan': plan,
    }), 200

# Daily /plex-dupe-fix run from cleanup_scheduler.
# PLEX_DUPE_FIX_DAILY: off | dry (default: plan only, writes the report) | apply.
# The report at PLEX_DUPE_FIX_REPORT is the last run's full plan, so a dry run
# can be compared against it before switching to apply. Pushes only when an
# apply run fails (scan error, delete/supersede error); everything else goes
# to the activity log.
PLEX_DUPE_FIX_REPORT = os.environ.get('PLEX_DUPE_FIX_REPORT', '/data/plex_dupe_fix_last.json')
_DUPE_FIX_FAIL_PREFIXES = ('FAILED', 'PERMISSION DENIED', 'delete failed', 'file not found')


def _plex_dupe_fix_daily_mode():
    v = (os.environ.get('PLEX_DUPE_FIX_DAILY') or 'dry').strip().lower()
    return v if v in ('off', 'dry', 'apply') else 'dry'


def _dupe_fix_failures(body):
    out = []
    for item in ((body or {}).get('plan') or {}).get('quality_upgrade') or []:
        for a in item.get('supersede') or []:
            res = a.get('result') or ''
            if res.startswith(_DUPE_FIX_FAIL_PREFIXES):
                out.append(f"{item.get('title')}: {a.get('basename')} -> {res}")
    return out


def _write_json_atomic(path, obj):
    d = os.path.dirname(path) or '.'
    os.makedirs(d, exist_ok=True)
    tmp = f'{path}.tmp'
    with open(tmp, 'w') as f:
        _json.dump(obj, f, indent=1, default=str)
    os.replace(tmp, path)


def plex_dupe_fix_daily():
    """Run /plex-dupe-fix in the background. Returns the report dict, or None when off."""
    mode = _plex_dupe_fix_daily_mode()
    if mode == 'off':
        return None
    qs = {'apply': '1'} if mode == 'apply' else {}
    if _dupe_confirm_mode() != 'off':
        qs['llm'] = '1'
    try:
        with app.test_request_context('/plex-dupe-fix', query_string=qs):
            res = plex_dupe_fix()
        resp, status = (res if isinstance(res, tuple) else (res, 200))
        body = resp.get_json() or {}
    except Exception as e:  # noqa: BLE001
        status, body = 500, {'ok': False, 'error': f'{type(e).__name__}: {e}'}
    failures = _dupe_fix_failures(body)
    report = {
        'ts': datetime.now().isoformat(timespec='seconds'),
        'mode': mode,
        'status': status,
        'ok': bool(body.get('ok')),
        'error': body.get('error'),
        'counts': body.get('counts') or {},
        'checks': body.get('checks') or {},
        'failures': failures,
        'plan': body.get('plan') or {},
    }
    try:
        _write_json_atomic(PLEX_DUPE_FIX_REPORT, report)
    except OSError as e:
        log.warning(f'plex dupe fix report write failed: {e}')
    c = report['counts']
    if report['ok']:
        n_sup = sum(len(i.get('supersede') or []) for i in report['plan'].get('quality_upgrade') or [])
        ck = report['checks']
        kept = (ck.get('rule_kept') or 0) + (ck.get('model_kept') or 0)
        summary = (f"{mode}: {c.get('quality_upgrade', 0)} titles, {n_sup} extra copies, "
                   f"{c.get('same_file_ghost', 0)} ghosts, {c.get('stale_entry', 0)} stale, "
                   f"{len(failures)} failed")
        if kept:
            summary += f', {kept} kept by checks'
        doubts = [f'{ck[k]} {k[6:]}' for k in ('model_different', 'model_unsure', 'model_other') if ck.get(k)]
        if ck.get('mode') == 'shadow' and doubts:
            summary += f" (shadow: model says {', '.join(doubts)})"
    else:
        summary = f"{mode}: did not run ({report['error']})"
    record_activity('plex_dupe_fix', summary)
    log.info(f'plex dupe fix daily {summary}')
    if mode == 'apply' and (not report['ok'] or failures):
        lines = failures[:8] if failures else [str(report['error'])]
        more = f'\n…and {len(failures) - 8} more' if len(failures) > 8 else ''
        try:
            send_pushover('Plex dupe fix failed', '\n'.join(lines) + more)
        except Exception as e:  # noqa: BLE001
            log.warning(f'plex dupe fix push failed: {e}')
    return report


# List Sonarr seasons where NO episode has a season-pack import in
# history — i.e. seasons that were only ever grabbed as individual
# episodes. Useful for finding candidates to re-grab as season packs
# (better quality consistency, easier to seed).
@app.route('/missing-season-packs', methods=['GET'])
def missing_season_packs():
    if not SONARR_API_KEY:
        return jsonify({'ok': False, 'error': 'no SONARR_API_KEY'}), 400
    try:
        r = requests.get(
            f'{SONARR_URL}/api/v3/series',
            headers={'X-Api-Key': SONARR_API_KEY},
            timeout=60,
        )
        r.raise_for_status()
        series_list = r.json()
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Sonarr fetch failed: {e}'}), 500
    results = []
    for s in series_list:
        if not s.get('monitored'):
            continue
        sid = s.get('id')
        for season in (s.get('seasons') or []):
            snum = season.get('seasonNumber')
            if snum == 0:
                continue
            stats = season.get('statistics') or {}
            episode_count = stats.get('episodeCount') or 0
            file_count = stats.get('episodeFileCount') or 0
            if episode_count == 0 or file_count == 0:
                continue
            if file_count < episode_count:
                continue
            try:
                efr = requests.get(
                    f'{SONARR_URL}/api/v3/episodefile',
                    headers={'X-Api-Key': SONARR_API_KEY},
                    params={'seriesId': sid},
                    timeout=20,
                )
                efr.raise_for_status()
                files = [f for f in (efr.json() or []) if f.get('seasonNumber') == snum]
            except Exception as e:
                log.warning(f'season-packs: episodeFile fetch failed for {sid}/{snum}: {e}')
                continue
            # A season pack import lands every episode under a single
            # pack folder (e.g. `FBI.S08.WEBRip.x265-Vyndros/…`), so
            # dirname(originalFilePath) is uniform across all files.
            # Individually-grabbed episodes each have their own parent.
            # Combine with (releaseGroup, quality) for extra robustness —
            # different release groups can never be from the same pack
            # even if names collide.
            def _pack_key(f):
                orig = f.get('originalFilePath') or ''
                parent = os.path.dirname(orig).lower() if orig else ''
                # Some Vyndros-style packs name every file by episode
                # title with no shared pack folder — fall back to
                # (releaseGroup, quality) which still collapses across
                # a real pack even when the parent is missing.
                return (
                    (f.get('releaseGroup') or '').lower(),
                    (f.get('quality', {}).get('quality', {}).get('name') or ''),
                    parent,
                )
            distinct_packs = {_pack_key(f) for f in files}
            # If every file shares releaseGroup + quality, treat as one
            # pack regardless of parent-dir variance — covers Vyndros
            # naming convention.
            groups = {(f.get('releaseGroup') or '').lower() for f in files}
            qualities = {(f.get('quality', {}).get('quality', {}).get('name') or '') for f in files}
            uniform_group_and_quality = len(groups) == 1 and len(qualities) == 1
            sample_parents = sorted({p[2] for p in distinct_packs if p[2]})[:3]
            if len(distinct_packs) > 1 and not uniform_group_and_quality:
                results.append({
                    'series_id': sid,
                    'series_title': s.get('title'),
                    'season': snum,
                    'episodes': episode_count,
                    'files': file_count,
                    'distinct_releases': len(distinct_packs),
                    'sample_groups': sorted(groups),
                    'sample_parents': sample_parents,
                })
    results.sort(key=lambda x: (x['series_title'].lower(), x['season']))
    return jsonify({
        'ok': True,
        'count': len(results),
        'search_hint': 'POST /api/v3/command {"name":"SeasonSearch","seriesId":ID,"seasonNumber":N} to Sonarr',
        'seasons': results,
    }), 200

# List unlabeled Deluge torrents matching TV patterns (SxxExx, "Season N",
# "Complete Series", TV-quality strings). These are typically pre-Sonarr
# leftovers — grabbed manually before this project. Read-only; returns
# the list so the user can decide what to do (relabel, move, delete).
@app.route('/unlabeled-tv-scan', methods=['GET'])
def unlabeled_tv_scan():
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'label', 'save_path', 'time_added', 'total_size', 'progress', 'state']],
                'id': 88,
            },
            timeout=30,
        )
        resp.raise_for_status()
        torrents = resp.json().get('result') or {}
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    tv_re = re.compile(
        r'(s\d{1,2}e\d{1,2}|season[\s._-]*\d+|complete[\s._-]series|\b\d{3,4}p[\s._-]*(hdtv|web|webrip))',
        re.IGNORECASE,
    )
    hits = []
    total_gb = 0.0
    for h, info in torrents.items():
        if (info.get('label') or '').strip():
            continue
        name = info.get('name') or ''
        if not tv_re.search(name):
            continue
        size_gb = round((info.get('total_size') or 0) / (1024**3), 2)
        total_gb += size_gb
        hits.append({
            'hash': h,
            'name': name,
            'save_path': info.get('save_path'),
            'size_gb': size_gb,
            'state': info.get('state'),
            'progress': info.get('progress'),
            'time_added': info.get('time_added'),
        })
    hits.sort(key=lambda x: x.get('time_added') or 0)
    return jsonify({
        'ok': True,
        'count': len(hits),
        'total_gb': round(total_gb, 2),
        'torrents': hits,
    }), 200

# Read-only preview of the queue-duplicate cleanup passes: runs both
# passes in dry-run mode and reports what WOULD be removed/superseded
# without deleting or relabeling anything. ?service=radarr|sonarr|both
# (default both).
@app.route('/queue-dupe-scan', methods=['GET'])
def queue_dupe_scan():
    service = (request.args.get('service') or 'both').lower()
    result = {'ok': True, 'service': service}
    if service in ('both', 'radarr'):
        result['radarr'] = cleanup_radarr_queue_dupes(dry_run=True)
    if service in ('both', 'sonarr'):
        result['sonarr'] = cleanup_sonarr_queue_dupes(dry_run=True)
    return jsonify(result), 200

@app.route('/removal-log', methods=['GET'])
def removal_log():
    try:
        limit = int(request.args.get('limit', 100))
    except ValueError:
        return jsonify({'ok': False, 'error': 'limit must be an integer'}), 400
    rows = read_removal_log(request.args.get('since') or None, min(limit, 1000))
    return jsonify({'ok': True, 'count': len(rows), 'entries': rows}), 200


@app.route('/llm-stats', methods=['GET'])
def llm_stats_route():
    try:
        try:
            days = int(request.args.get('days', '7'))
        except (TypeError, ValueError):
            days = 7
        days = max(1, min(90, days))
        stats = llm_advisor.llm_stats(llm_advisor.read_decision_rows(LLM_DECISIONS_LOG), days=days)
        return jsonify({'ok': True, 'days': days, 'kinds': stats, 'lines': llm_advisor.llm_stats_lines(stats)}), 200
    except Exception as e:
        return jsonify({'ok': False, 'error': type(e).__name__}), 200


@app.route('/llm-decisions', methods=['GET'])
def llm_decisions():
    try:
        limit_raw = request.args.get('limit', '50')
        try:
            limit = int(limit_raw)
        except (TypeError, ValueError):
            limit = 50
        if limit < 0:
            limit = 0
        elif limit > 1000:
            limit = 1000
        disagree_raw = request.args.get('disagree', '').lower()
        disagree = disagree_raw in ('1', 'true', 'yes')
        rows = collections.deque(maxlen=limit)  # bounded: the log grows forever
        try:
            with open(LLM_DECISIONS_LOG, encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = _json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(rec, dict):
                        continue
                    if disagree and rec.get('agree') is not False:
                        continue
                    rows.append(rec)
        except OSError:
            rows = []
        kept = list(rows)
        return jsonify({'ok': True, 'count': len(kept), 'entries': kept}), 200
    except Exception:
        return jsonify({'ok': True, 'count': 0, 'entries': []}), 200


@app.route('/llm-layers', methods=['GET'])
def llm_layers():
    """Which decision layers each kind uses, in order (no keys or URLs). Paid layers appear only behind a free one."""
    try:
        out = dict(llm_advisor.layer_status(os.environ), ok=True)
        try:
            out['local_now'] = llm_advisor.local_now(os.environ)
        except Exception:  # noqa: BLE001
            out['local_now'] = None
        return jsonify(out), 200
    except Exception as e:  # noqa: BLE001
        return jsonify({'ok': False, 'error': type(e).__name__}), 500


@app.route('/llm-spend', methods=['GET'])
def llm_spend():
    month = request.args.get('month') or datetime.now().strftime('%Y-%m')
    if not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', month):
        return jsonify({'ok': False, 'error': 'month must be YYYY-MM'}), 400
    try:
        layers = llm_advisor.spend_summary(LLM_DECISIONS_LOG, month)
    except Exception:
        layers = {}
    return jsonify({'ok': True, 'month': month, 'layers': layers}), 200


# Cross-reference Deluge completed torrents against Radarr/Sonarr state
# to surface the "grabbed → downloaded → never imported" failures that
# the queue endpoint hides once retries expire.
#
#   bucket_failed_import: Deluge torrent labeled radarr/radarr-upgrade,
#     progress ~100, but the matching Radarr movie has hasFile=false.
#     This is the actionable list — real failed imports.
#   bucket_no_seed: Radarr hasFile=true but no torrent name/file basename
#     matches in Deluge. Not a failure, just not seeding anymore.
#   bucket_orphan_torrent: labeled radarr/radarr-upgrade but no Radarr
#     movie matches the torrent name at all.
@app.route('/import-audit', methods=['GET'])
def import_audit():
    service = (request.args.get('service') or 'radarr').lower()
    if service != 'radarr':
        return jsonify({'ok': False, 'error': 'only radarr supported currently'}), 400
    if not RADARR_API_KEY:
        return jsonify({'ok': False, 'error': 'no RADARR_API_KEY'}), 400
    try:
        r = requests.get(
            f'{RADARR_URL}/api/v3/movie',
            headers={'X-Api-Key': RADARR_API_KEY},
            timeout=60,
        )
        r.raise_for_status()
        movies = r.json()
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Radarr fetch failed: {e}'}), 500
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'label', 'save_path', 'files', 'progress', 'state']],
                'id': 77,
            },
            timeout=30,
        )
        resp.raise_for_status()
        torrents = resp.json().get('result') or {}
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Deluge fetch failed: {e}'}), 500
    radarr_labels = {'radarr', 'radarr-upgrade'}
    seed_basenames = set()
    for h, info in torrents.items():
        n = info.get('name')
        if n:
            seed_basenames.add(os.path.basename(n))
        for f in (info.get('files') or []):
            p = f.get('path') if isinstance(f, dict) else str(f)
            if p:
                seed_basenames.add(os.path.basename(p))
    bucket_failed = []
    bucket_no_seed = []
    bucket_orphan = []
    matched_movie_ids = set()
    for h, info in torrents.items():
        if (info.get('label') or '').lower() not in radarr_labels:
            continue
        if (info.get('progress') or 0) < 99.0:
            continue
        tname = info.get('name') or ''
        hit = None
        for m in movies:
            titles = {
                (m.get('title') or '').lower(),
                (m.get('originalTitle') or '').lower(),
            }
            titles.discard('')
            if torrent_matches_any_title(tname, titles):
                hit = m
                break
        if not hit:
            bucket_orphan.append({
                'hash': h,
                'name': tname,
                'label': info.get('label'),
                'save_path': info.get('save_path'),
            })
            continue
        matched_movie_ids.add(hit.get('id'))
        if not hit.get('hasFile'):
            bucket_failed.append({
                'movie_id': hit.get('id'),
                'title': hit.get('title'),
                'year': hit.get('year'),
                'hash': h,
                'torrent_name': tname,
                'save_path': info.get('save_path'),
                'state': info.get('state'),
            })
    for m in movies:
        if not m.get('hasFile'):
            continue
        mf = m.get('movieFile') or {}
        rel = mf.get('relativePath') or (mf.get('path') or '')
        base = os.path.basename(rel) if rel else ''
        if not base:
            continue
        if base in seed_basenames:
            continue
        bucket_no_seed.append({
            'movie_id': m.get('id'),
            'title': m.get('title'),
            'year': m.get('year'),
            'tracked_file': base,
            'size_gb': round((mf.get('size') or 0) / (1024**3), 2),
        })
    return jsonify({
        'ok': True,
        'service': service,
        'totals': {
            'radarr_movies': len(movies),
            'deluge_torrents': len(torrents),
            'radarr_labeled_torrents': sum(1 for i in torrents.values() if (i.get('label') or '').lower() in radarr_labels),
        },
        'bucket_failed_import': bucket_failed,
        'bucket_orphan_torrent': bucket_orphan,
        'bucket_no_seed': bucket_no_seed,
        'counts': {
            'failed_import': len(bucket_failed),
            'orphan_torrent': len(bucket_orphan),
            'no_seed': len(bucket_no_seed),
        },
    }), 200

# Bulk sweep for torrents stuck wearing the '-upgrade' label despite their
# import having actually completed already. The 2026-07-18 fix
# (relabel_download_to_base, called from handle_upgrade_import) only flips
# the tag going forward, at the moment a webhook fires -- it never backfilled
# torrents that were already stuck before that fix landed, and identification
# failures (messy names, season packs) can still let new ones slip through.
# This finds them independently, by cross-referencing completed (progress
# >= 99%) upgrade-labeled torrents against Radarr/Sonarr's own import state,
# the same proven pattern /import-audit already uses for Radarr.
#
# Radarr: torrent title-matched to a movie; movie.hasFile == true means the
# import landed and the tag is stale.
# Sonarr: torrent title-matched to a series; season number parsed from the
# torrent name (S01, S01E02, etc.) -- if it can't be parsed, the torrent is
# skipped rather than guessed at. episodeFileCount >= episodeCount for that
# season means the import (single episode or full pack) landed.
#
# Defaults to dry-run (?apply=1 to actually flip labels), matching the
# convention every other bulk-action endpoint here already uses.
# (SEASON_RE is defined near EPISODE_RE at the top of the file.)

@app.route('/fix-stuck-upgrade-tags', methods=['GET', 'POST'])
def fix_stuck_upgrade_tags():
    service = (request.args.get('service') or 'both').lower()
    apply = request.args.get('apply') == '1'
    results = {'radarr': [], 'sonarr': []}
    errors = []

    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'label', 'progress']],
                'id': 94,
            },
            timeout=30,
        )
        resp.raise_for_status()
        torrents = resp.json().get('result') or {}
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Deluge fetch failed: {e}'}), 500

    if service in ('radarr', 'both') and RADARR_API_KEY:
        try:
            r = requests.get(f'{RADARR_URL}/api/v3/movie', headers={'X-Api-Key': RADARR_API_KEY}, timeout=60)
            r.raise_for_status()
            movies = r.json()
        except Exception as e:
            errors.append(f'Radarr fetch failed: {e}')
            movies = []
        for h, info in torrents.items():
            if (info.get('label') or '').lower() != RADARR_UPG_LABEL.lower():
                continue
            if (info.get('progress') or 0) < 99.0:
                continue
            tname = info.get('name') or ''
            hit = None
            for m in movies:
                titles = {(m.get('title') or '').lower(), (m.get('originalTitle') or '').lower()}
                titles.discard('')
                if torrent_matches_any_title(tname, titles):
                    hit = m
                    break
            if not hit or not hit.get('hasFile'):
                continue
            entry = {'hash': h, 'name': tname, 'movie_title': hit.get('title'), 'year': hit.get('year')}
            if apply:
                result, _ = relabel_download_to_base(h, 'Radarr')
                entry['result'] = result
                if result == 'flipped':
                    record_activity('fix-stuck-upgrade-tags', f'Radarr: flipped stale upgrade tag on "{tname}"')
            results['radarr'].append(entry)

    if service in ('sonarr', 'both') and SONARR_API_KEY:
        try:
            r = requests.get(f'{SONARR_URL}/api/v3/series', headers={'X-Api-Key': SONARR_API_KEY}, timeout=60)
            r.raise_for_status()
            series_list = r.json()
        except Exception as e:
            errors.append(f'Sonarr fetch failed: {e}')
            series_list = []
        for h, info in torrents.items():
            if (info.get('label') or '').lower() != SONARR_UPG_LABEL.lower():
                continue
            if (info.get('progress') or 0) < 99.0:
                continue
            tname = info.get('name') or ''
            season_match = SEASON_RE.search(tname)
            if not season_match:
                continue  # can't safely determine which season -- skip rather than guess
            season_num = int(season_match.group(1))
            hit = None
            for s in series_list:
                titles = {(s.get('title') or '').lower()}
                titles |= {(t.get('title') or '').lower() for t in (s.get('alternateTitles') or [])}
                titles.discard('')
                if torrent_matches_any_title(tname, titles):
                    hit = s
                    break
            if not hit:
                continue
            season = next((sn for sn in (hit.get('seasons') or []) if sn.get('seasonNumber') == season_num), None)
            if not season:
                continue
            stats = season.get('statistics') or {}
            episode_count = stats.get('episodeCount') or 0
            file_count = stats.get('episodeFileCount') or 0
            if episode_count == 0 or file_count < episode_count:
                continue  # season not fully imported yet -- correctly still throttled
            entry = {'hash': h, 'name': tname, 'series_title': hit.get('title'), 'season': season_num}
            if apply:
                result, _ = relabel_download_to_base(h, 'Sonarr')
                entry['result'] = result
                if result == 'flipped':
                    record_activity('fix-stuck-upgrade-tags', f'Sonarr: flipped stale upgrade tag on "{tname}"')
            results['sonarr'].append(entry)

    return jsonify({
        'ok': True,
        'apply': apply,
        'errors': errors,
        'counts': {k: len(v) for k, v in results.items()},
        'radarr': results['radarr'],
        'sonarr': results['sonarr'],
    }), 200

# Radarr movies whose tracked file lacks surround audio, HDR, and x265.
# All three markers = "modern release"; missing all three = older encode
# worth flagging for upgrade. Query args:
#   ?missing=surround,hdr,x265 (any/all; default: all three)
@app.route('/quality-audit', methods=['GET'])
def quality_audit():
    if not RADARR_API_KEY:
        return jsonify({'ok': False, 'error': 'no RADARR_API_KEY'}), 400
    want_missing = {s.strip().lower() for s in (request.args.get('missing') or 'surround,hdr,x265').split(',') if s.strip()}
    try:
        r = requests.get(
            f'{RADARR_URL}/api/v3/movie',
            headers={'X-Api-Key': RADARR_API_KEY},
            timeout=60,
        )
        r.raise_for_status()
        movies = r.json()
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Radarr fetch failed: {e}'}), 500
    hits = []
    for m in movies:
        if not m.get('hasFile'):
            continue
        mf = m.get('movieFile') or {}
        mi = mf.get('mediaInfo') or {}
        channels = mi.get('audioChannels') or 0
        video_codec = (mi.get('videoCodec') or '').lower()
        dyn_range = (mi.get('videoDynamicRange') or '').lower()
        dyn_type = (mi.get('videoDynamicRangeType') or '').lower()
        rel = mf.get('relativePath') or ''
        rel_l = rel.lower()
        # Fall back to filename markers when mediaInfo is missing
        has_surround = channels >= 5.1 or any(t in rel_l for t in ['5.1', '7.1', 'atmos', 'truehd', 'ddp', 'dts'])
        # HDR fallback markers: real releases use dot/space delimited tags
        # like `.DV.`, `.DoVi.`, `.HDR10+.`. Match with delimiters so we
        # don't falsely fire on words that contain "dv" or "hdr" as
        # substrings.
        has_hdr = bool(dyn_range) or any(
            t in rel_l for t in [
                '.hdr.', ' hdr ', '.hdr10.', '.hdr10+.', '.dv.', ' dv ',
                '.dovi.', 'dolby.vision', 'dolby vision', '.uhd.',
            ]
        )
        has_x265 = 'x265' in video_codec or 'hevc' in video_codec or any(t in rel_l for t in ['x265', 'hevc', 'h265', 'h.265'])
        missing = set()
        if not has_surround:
            missing.add('surround')
        if not has_hdr:
            missing.add('hdr')
        if not has_x265:
            missing.add('x265')
        # match rule: movie qualifies if it's missing every marker the caller asked about
        if not want_missing.issubset(missing):
            continue
        hits.append({
            'id': m.get('id'),
            'title': m.get('title'),
            'year': m.get('year'),
            'file': rel,
            'size_gb': round((mf.get('size') or 0) / (1024**3), 2),
            'channels': channels,
            'video_codec': video_codec,
            'dyn_range': dyn_range or dyn_type or None,
            'missing': sorted(missing),
        })
    hits.sort(key=lambda x: (x['title'] or '').lower())
    return jsonify({
        'ok': True,
        'want_missing': sorted(want_missing),
        'count': len(hits),
        'search_hint': 'POST /api/v3/command {"name":"MoviesSearch","movieIds":[ID]}',
        'movies': hits,
    }), 200

# List monitored Radarr movies with hasFile=false — the gap-fill list.
# Returns enough metadata to prioritize (release dates, availability,
# added date, quality profile, tags). Sort options exposed via ?sort=.
# Trigger searches one at a time via:
#   curl -X POST http://radarr/api/v3/command -d '{"name":"MoviesSearch","movieIds":[ID]}'
@app.route('/missing-movies', methods=['GET'])
def missing_movies():
    if not RADARR_API_KEY:
        return jsonify({'ok': False, 'error': 'no RADARR_API_KEY'}), 400
    sort_by = (request.args.get('sort') or 'added').lower()
    include_unmonitored = request.args.get('unmonitored', '').lower() in ('1', 'true', 'yes')
    try:
        r = requests.get(
            f'{RADARR_URL}/api/v3/movie',
            headers={'X-Api-Key': RADARR_API_KEY},
            timeout=60,
        )
        r.raise_for_status()
        movies = r.json()
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Radarr fetch failed: {e}'}), 500
    missing = []
    for m in movies:
        if m.get('hasFile'):
            continue
        if not include_unmonitored and not m.get('monitored'):
            continue
        missing.append({
            'id': m.get('id'),
            'title': m.get('title'),
            'year': m.get('year'),
            'monitored': m.get('monitored'),
            'added': m.get('added'),
            'minimum_availability': m.get('minimumAvailability'),
            'status': m.get('status'),
            'in_cinemas': m.get('inCinemas'),
            'digital_release': m.get('digitalRelease'),
            'physical_release': m.get('physicalRelease'),
            'quality_profile_id': m.get('qualityProfileId'),
            'tags': m.get('tags') or [],
            'tmdb_id': m.get('tmdbId'),
        })
    sort_keys = {
        'added': lambda x: x.get('added') or '',
        'year': lambda x: x.get('year') or 0,
        'title': lambda x: (x.get('title') or '').lower(),
        'digital': lambda x: x.get('digital_release') or '',
        'physical': lambda x: x.get('physical_release') or '',
        'cinemas': lambda x: x.get('in_cinemas') or '',
    }
    key_fn = sort_keys.get(sort_by, sort_keys['added'])
    reverse = sort_by in ('added', 'year', 'digital', 'physical', 'cinemas')
    missing.sort(key=key_fn, reverse=reverse)
    return jsonify({
        'ok': True,
        'count': len(missing),
        'sort': sort_by,
        'search_hint': 'POST /api/v3/command {"name":"MoviesSearch","movieIds":[ID]} to Radarr',
        'movies': missing,
    }), 200

# Emergency revert for the mass-superseded-relabel bug. Flips every
# torrent currently labeled `superseded` back to `radarr` or `sonarr`
# based on which system knows about it. Idempotent; safe to hit twice.
@app.route('/revert-superseded', methods=['POST'])
def revert_superseded():
    try:
        deluge_login()
        torrents = get_all_torrents(force=True)
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    reverted = 0
    skipped = 0
    for h, info in torrents.items():
        if info.get('label') != SUPERSEDED_LABEL:
            continue
        name = info.get('name', '').lower()
        # Guess the source by looking at the file extension pattern —
        # single .mkv/.mp4 is usually a Radarr movie, folders full of
        # SxxExx are Sonarr. Fall back to radarr since it's the most
        # common relabel target from the bad dedup pass.
        new_label = 'sonarr' if EPISODE_RE.search(name) else 'radarr'
        try:
            set_torrent_label(h, new_label)
            reverted += 1
        except Exception as e:
            log.warning(f'revert: failed to relabel {h}: {e}')
            skipped += 1
    return jsonify({'ok': True, 'reverted': reverted, 'skipped': skipped}), 200

# Surgical fix for a single mislabeled torrent — e.g. an in-flight upgrade
# grab the (now-fixed) dedup pass wrongly tagged superseded before it
# finished downloading. Unlike /revert-superseded (which flips EVERY
# superseded torrent back and can't tell good relabels from bad ones), this
# targets one hash. Body OR query: hash=<hash>, label=<label> (default
# 'radarr-upgrade').
@app.route('/torrent-relabel', methods=['POST'])
def torrent_relabel():
    torrent_hash = (request.args.get('hash') or '').lower().strip()
    label = request.args.get('label', '').strip()
    if not torrent_hash or not label:
        body = request.get_json(silent=True) or {}
        torrent_hash = torrent_hash or (body.get('hash') or '').lower().strip()
        label = label or (body.get('label') or RADARR_UPG_LABEL).strip()
    if not torrent_hash:
        return jsonify({'ok': False, 'error': 'hash required (query or body)'}), 400
    try:
        deluge_login()
        ensure_label_exists_named(label)
        set_torrent_label(torrent_hash, label)
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    return jsonify({'ok': True, 'hash': torrent_hash, 'label': label}), 200

# Manual trigger for the dedup pass — use to verify the fixed matcher
# behaves before waiting for the 24h scheduled tick.
@app.route('/run-dedup', methods=['POST'])
def run_dedup():
    dry_run = request.args.get('dry_run', '').lower() in ('1', 'true', 'yes')
    threading.Thread(target=dedup_via_radarr, args=(dry_run,), daemon=True).start()
    threading.Thread(target=dedup_via_sonarr, args=(dry_run,), daemon=True).start()
    return jsonify({
        'ok': True,
        'dry_run': dry_run,
        'message': f'dedup passes started{" (DRY RUN — no changes will be made)" if dry_run else ""}; check container logs',
    }), 200

# Manual trigger for cleanup_superseded — remove torrents currently
# labeled `superseded` that have been seeding at least SEED_DAYS.
@app.route('/run-cleanup', methods=['POST'])
def run_cleanup():
    threading.Thread(target=cleanup_superseded, daemon=True).start()
    return jsonify({'ok': True, 'message': f'cleanup started; will remove superseded torrents seeded ≥ {SEED_DAYS} days'}), 200

# Manual trigger for cleanup_stalled_seeds. GET (or POST without ?apply=1)
# previews candidates without removing anything or touching the saved
# upload-baseline state. ?apply=1 runs it for real. Note: a preview run
# only finds candidates once a real (non-dry) run has recorded at least
# one prior week's baseline — the first-ever run for a torrent always
# just baselines it, dry or not.
@app.route('/run-stalled-seeds', methods=['GET', 'POST'])
def run_stalled_seeds():
    apply = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    candidates = cleanup_stalled_seeds(dry_run=not apply)
    return jsonify({
        'ok': True,
        'dry_run': not apply,
        'count': len(candidates),
        'candidates': candidates,
    }), 200


# Upgrade-lane cap: preview by default, ?apply=1 drops the untouched overflow now.
@app.route('/upgrade-lane-cap', methods=['GET', 'POST'])
def upgrade_lane_cap_route():
    apply = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    return jsonify(dict(enforce_upgrade_lane_cap(dry_run=not apply), ok=True)), 200


# Seed retirement: preview by default, ?apply=1 runs one batch now.
@app.route('/retire-seeds', methods=['GET', 'POST'])
def retire_seeds_route():
    apply = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    return jsonify(dict(retire_old_seeds(dry_run=not apply), ok=True)), 200

# Seed activity report (latest scheduled run): verdict counts, tl/other split, GB uploaded. ?detail=1 adds the
# per-hash rows (hash, allowlisted label, tracker class, verdict, reason; no names, paths or hosts). Read-only.
@app.route('/seed-activity', methods=['GET'])
def seed_activity_route():
    try:
        with open(SEED_ACTIVITY_REPORT) as f:
            rep = _json.load(f)
    except (OSError, ValueError):
        return jsonify({'ok': False, 'error': 'no seed activity report yet'}), 404
    detail = request.args.get('detail', '').lower() in ('1', 'true', 'yes')
    return jsonify(dict(seed_activity.counts_only(rep, detail), ok=True)), 200

# Scan an Incomplete directory for files not backed by any Deluge torrent.
# Deluge parks in-progress downloads under DOWNLOADS_MOUNT/Incomplete; when
# a torrent gets removed (or crashes) mid-download the partial files can
# be left behind as orphans. This surfaces anything on disk whose basename
# does not correspond to a name/file of a currently-tracked torrent.
# Dry-run default. ?apply=1 deletes.
@app.route('/incomplete-orphans', methods=['GET', 'POST'])
def incomplete_orphans():
    apply = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    downloads_root = os.environ.get('DOWNLOADS_MOUNT', '/data/Downloads')
    incomplete_dir = os.path.join(downloads_root, 'Incomplete')
    if not os.path.isdir(incomplete_dir):
        return jsonify({'ok': False, 'error': f'{incomplete_dir} not a directory'}), 400
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'save_path', 'files']],
                'id': 96,
            },
            timeout=30,
        )
        resp.raise_for_status()
        torrents = resp.json().get('result') or {}
    except Exception as e:
        return jsonify({'ok': False, 'error': f'deluge fetch failed: {e}'}), 500
    # Union of every top-level name a torrent might land on disk as: the
    # torrent's `name`, plus the first path segment of each file entry.
    tracked_names = set()
    for info in torrents.values():
        n = info.get('name')
        if n:
            tracked_names.add(n)
        for f in (info.get('files') or []):
            p = f.get('path') if isinstance(f, dict) else str(f)
            if p:
                tracked_names.add(p.split('/', 1)[0])
    orphans = []
    kept = []
    for entry in sorted(os.listdir(incomplete_dir)):
        full = os.path.join(incomplete_dir, entry)
        try:
            size = _du(full)
        except Exception:
            size = 0
        rec = {
            'name': entry,
            'path': full,
            'size_gb': round(size / (1024**3), 2),
            'is_dir': os.path.isdir(full),
        }
        if entry in tracked_names:
            kept.append(rec)
            continue
        if apply:
            try:
                if os.path.isdir(full):
                    import shutil
                    shutil.rmtree(full)
                else:
                    os.remove(full)
                rec['result'] = 'deleted'
            except Exception as e:
                rec['result'] = f'FAILED: {e}'
        orphans.append(rec)
    return jsonify({
        'ok': True,
        'apply': apply,
        'incomplete_dir': incomplete_dir,
        'counts': {'orphans': len(orphans), 'tracked': len(kept)},
        'orphans': orphans,
        'tracked': kept,
    }), 200

# Same purpose as /incomplete-orphans, for the Complete directory instead.
# Complete is riskier than Incomplete: it also holds the long-term library
# folder(s) Radarr/Sonarr point at directly, not just in-flight downloads --
# a naive top-level scan would flag those folders themselves as "orphans"
# (nothing in Deluge is literally named "radarr" or "sonarr") and rmtree the
# entire library. COMPLETE_PROTECTED_NAMES (comma-separated top-level names,
# case-insensitive) must be set and non-empty before ?apply=1 is allowed to
# delete anything -- dry-run (default) still works without it configured, so
# you can see what's actually at the top level of Complete and its sizes
# before deciding what to protect. Any entry matching a protected name is
# always kept, regardless of tracked status.
@app.route('/complete-orphans', methods=['GET', 'POST'])
def complete_orphans():
    apply = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    downloads_root = os.environ.get('DOWNLOADS_MOUNT', '/data/Downloads')
    complete_dir = os.path.join(downloads_root, 'Complete')
    if not os.path.isdir(complete_dir):
        return jsonify({'ok': False, 'error': f'{complete_dir} not a directory'}), 400
    protected_raw = os.environ.get('COMPLETE_PROTECTED_NAMES', '')
    protected = {p.strip().lower() for p in protected_raw.split(',') if p.strip()}
    if apply and not protected:
        return jsonify({
            'ok': False,
            'error': (
                'COMPLETE_PROTECTED_NAMES is not set -- refusing to apply deletions on Complete '
                'until the long-term library folder name(s) are explicitly protected. Run a '
                'dry-run first (no ?apply) to see the top-level names, set COMPLETE_PROTECTED_NAMES '
                '(comma-separated, e.g. "radarr,sonarr") in docker-compose.yml, then retry.'
            ),
        }), 400
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'save_path', 'files']],
                'id': 97,
            },
            timeout=30,
        )
        resp.raise_for_status()
        torrents = resp.json().get('result') or {}
    except Exception as e:
        return jsonify({'ok': False, 'error': f'deluge fetch failed: {e}'}), 500
    tracked_names = set()
    for info in torrents.values():
        n = info.get('name')
        if n:
            tracked_names.add(n)
        for f in (info.get('files') or []):
            p = f.get('path') if isinstance(f, dict) else str(f)
            if p:
                tracked_names.add(p.split('/', 1)[0])
    orphans = []
    kept = []
    protected_hit = []
    for entry in sorted(os.listdir(complete_dir)):
        full = os.path.join(complete_dir, entry)
        try:
            size = _du(full)
        except Exception:
            size = 0
        rec = {
            'name': entry,
            'path': full,
            'size_gb': round(size / (1024**3), 2),
            'is_dir': os.path.isdir(full),
        }
        if entry.lower() in protected:
            rec['reason'] = 'protected (long-term library folder)'
            protected_hit.append(rec)
            continue
        if entry in tracked_names:
            kept.append(rec)
            continue
        # Untracked alone isn't enough to call something safe to delete --
        # a file mid-import (not yet picked up by Radarr/Sonarr) would also
        # look untracked for a brief window. Gate on age too, same SEED_DAYS
        # threshold already used elsewhere in this file for "safe to clean
        # up" decisions -- only something untracked AND stale for that long
        # is treated as a real orphan eligible for deletion.
        try:
            age_days = (time.time() - os.path.getmtime(full)) / 86400
        except Exception:
            age_days = 0
        rec['age_days'] = round(age_days, 1)
        if age_days < SEED_DAYS:
            rec['reason'] = f'untracked but only {age_days:.1f}d old (< {SEED_DAYS}d threshold) -- not deleted'
            kept.append(rec)
            continue
        if apply:
            try:
                if os.path.isdir(full):
                    import shutil
                    shutil.rmtree(full)
                else:
                    os.remove(full)
                rec['result'] = 'deleted'
            except Exception as e:
                rec['result'] = f'FAILED: {e}'
        orphans.append(rec)
    return jsonify({
        'ok': True,
        'apply': apply,
        'complete_dir': complete_dir,
        'protected_names': sorted(protected),
        'min_age_days': SEED_DAYS,
        'counts': {'orphans': len(orphans), 'tracked': len(kept), 'protected': len(protected_hit)},
        'orphans': orphans,
        'tracked': kept,
        'protected': protected_hit,
    }), 200

def _du(path):
    if not os.path.exists(path):
        return 0
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            fp = os.path.join(root, f)
            try:
                total += os.path.getsize(fp)
            except OSError:
                pass
    return total

# Remove a single torrent by hash, deleting files. Use for the
# "superseded + still incomplete + not worth finishing" case (Radarr
# has already moved on to a newer release, so the partial download is
# dead weight). Body OR query: hash=<hash>. Dry-run default.
@app.route('/torrent-purge', methods=['POST', 'GET'])
def torrent_purge():
    apply = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    torrent_hash = (request.args.get('hash') or '').lower().strip()
    if not torrent_hash:
        body = request.get_json(silent=True) or {}
        torrent_hash = (body.get('hash') or '').lower().strip()
    if not torrent_hash:
        return jsonify({'ok': False, 'error': 'hash required (query or body)'}), 400
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrent_status',
                'params': [torrent_hash, ['name', 'label', 'save_path', 'progress']],
                'id': 97,
            },
            timeout=10,
        )
        resp.raise_for_status()
        info = resp.json().get('result') or {}
    except Exception as e:
        return jsonify({'ok': False, 'error': f'deluge fetch failed: {e}'}), 500
    if not info:
        return jsonify({'ok': False, 'error': f'no torrent with hash {torrent_hash}'}), 404
    result = {
        'hash': torrent_hash,
        'name': info.get('name'),
        'label': info.get('label'),
        'save_path': info.get('save_path'),
        'progress': info.get('progress'),
    }
    if not apply:
        result['note'] = 'dry-run — pass ?apply=1 to remove torrent + files'
        return jsonify({'ok': True, 'apply': False, 'target': result}), 200
    try:
        r = remove_torrent(torrent_hash)
        if r == DEFERRED:
            result['result'] = f'deferred: seed floor ({SEED_DAYS}d) not met, torrent kept'
            return jsonify({'ok': True, 'apply': True, 'deferred': True, 'target': result}), 200
        record_activity('cleanup', f'Manually purged "{info.get("name")}" via /torrent-purge (label: {info.get("label")})')
        result['result'] = 'removed torrent + files'
    except Exception as e:
        result['result'] = f'FAILED: {e}'
        return jsonify({'ok': False, 'apply': True, 'target': result}), 500
    return jsonify({'ok': True, 'apply': True, 'target': result}), 200

# Bulk-remove superseded torrents sitting in Deluge's own 'Queued' state —
# waiting behind the active-torrent limit, not transferring, nothing to
# lose by going now (Deluge's queue can hold a torrent here at any
# progress %, not just 0, so this checks state rather than progress).
# Unlike cleanup_superseded (which waits SEED_DAYS before sweeping), these
# aren't seeding anything either. Dry-run default, apply=1 to remove.
@app.route('/purge-unstarted-superseded', methods=['POST', 'GET'])
def purge_unstarted_superseded():
    apply = request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    try:
        deluge_login()
        torrents = get_all_torrents(force=True)
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    targets = queued_superseded_targets(torrents)
    if not apply:
        return jsonify({'ok': True, 'apply': False, 'count': len(targets), 'targets': targets,
                         'note': 'dry-run — pass ?apply=1 to remove these torrents + files'}), 200
    removed, failed = purge_queued_superseded(targets)
    return jsonify({'ok': True, 'apply': True, 'removed': removed, 'failed': failed}), 200

# Report-only audit of everything labeled `superseded`: how long each has
# been seeding, whether it's already past SEED_DAYS (i.e. would be swept
# by the next cleanup run), and whether its save_path is under SEEDING_DIR
# (where superseded torrents should live so Radarr/Sonarr don't re-see them).
# Use this before /run-cleanup or a monthly upgrade to eyeball what's about
# to disappear and catch any misfiled torrents.
@app.route('/superseded-audit', methods=['GET'])
def superseded_audit():
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'label', 'save_path', 'seeding_time', 'total_size', 'progress', 'state']],
                'id': 95,
            },
            timeout=30,
        )
        resp.raise_for_status()
        torrents = resp.json().get('result') or {}
    except Exception as e:
        return jsonify({'ok': False, 'error': f'deluge fetch failed: {e}'}), 500
    threshold = SEED_DAYS * 86400
    seeding_dir_norm = SEEDING_DIR.rstrip('/')
    ready_to_delete = []
    misfiled = []
    still_seeding = []
    for h, info in torrents.items():
        if info.get('label') != SUPERSEDED_LABEL:
            continue
        seed_sec = info.get('seeding_time') or 0
        save_path = (info.get('save_path') or '').rstrip('/')
        in_seeding_dir = save_path == seeding_dir_norm or save_path.startswith(seeding_dir_norm + '/')
        entry = {
            'hash': h,
            'name': info.get('name'),
            'save_path': save_path,
            'seed_days': round(seed_sec / 86400, 1),
            'size_gb': round((info.get('total_size') or 0) / (1024**3), 2),
            'in_seeding_dir': in_seeding_dir,
            'progress': info.get('progress'),
            'state': info.get('state'),
        }
        if not in_seeding_dir:
            entry['expected_dir'] = seeding_dir_norm
            misfiled.append(entry)
        if seed_sec >= threshold:
            ready_to_delete.append(entry)
        else:
            still_seeding.append(entry)
    ready_to_delete.sort(key=lambda x: -x['seed_days'])
    still_seeding.sort(key=lambda x: -x['seed_days'])
    return jsonify({
        'ok': True,
        'seed_days_threshold': SEED_DAYS,
        'seeding_dir': seeding_dir_norm,
        'counts': {
            'ready_to_delete': len(ready_to_delete),
            'still_seeding': len(still_seeding),
            'misfiled': len(misfiled),
        },
        'ready_to_delete': ready_to_delete,
        'still_seeding': still_seeding,
        'misfiled': misfiled,
    }), 200

# Synchronous single-pass bulk search -- one bounded yearly-upgrade pass per
# service (at most UPGRADE_BATCH_SIZE items from the persisted cursor), so it
# is safe to run inline and report what was searched in the response body.
@app.route('/run-bulk-search', methods=['POST'])
def run_bulk_search_route():
    service = (request.args.get('service') or 'radarr').lower()
    if service not in ('radarr', 'sonarr'):
        return jsonify({'ok': False, 'error': 'service must be radarr or sonarr'}), 400
    state_before = _load_upgrade_state().get(service) or {}
    cursor_before = state_before.get('cursor', 0)
    if service == 'radarr':
        radarr_bulk_search()
    else:
        sonarr_bulk_search()
    entry_after = _load_upgrade_state().get(service) or {}
    return jsonify({
        'ok': True,
        'service': service,
        'cursor_before': cursor_before,
        'cursor_after': entry_after.get('cursor'),
        'last_run': entry_after.get('last_run'),
    }), 200

# Manual trigger for the monthly upgrade cycle. Full cycle with the
# normal 30/5-minute waits by default; ?skip_waits=1 replaces them with
# a short interval so you can watch the whole pipeline end-to-end.
# ?service=radarr|sonarr|both (default both, radarr first).
@app.route('/run-monthly-upgrade', methods=['POST'])
def run_monthly_upgrade():
    skip_waits = request.args.get('skip_waits', '').lower() in ('1', 'true', 'yes')
    service = (request.args.get('service') or 'both').lower()
    if service not in ('radarr', 'sonarr', 'both'):
        return jsonify({'ok': False, 'error': 'service must be radarr, sonarr or both'}), 400
    services = ['radarr', 'sonarr'] if service == 'both' else [service]
    waits = (10, 30) if skip_waits else (1800, 300)
    def _cycle():
        log.info(f'Manual monthly upgrade cycle starting ({service}, skip_waits={skip_waits})')
        for svc in services:
            monthly_upgrade_cycle(svc, *waits)
        log.info('Running final label verification pass before marking cycle complete...')
        fixed = verify_and_fix_labels(services)
        log.info(f'Manual monthly upgrade cycle complete (verification fixed {len(fixed)} torrent(s))')
    threading.Thread(target=_cycle, daemon=True).start()
    return jsonify({
        'ok': True,
        'service': service,
        'skip_waits': skip_waits,
        'message': 'monthly upgrade cycle started; watch container logs',
    }), 200

# Standalone label-verification pass -- can be run any time independent of a
# full monthly-upgrade cycle, e.g. to catch stragglers after a fast manual
# run. Synchronous (a handful of quick API calls), so the response itself
# reports what was fixed rather than needing to check container logs.
@app.route('/verify-labels', methods=['GET', 'POST'])
def verify_labels_route():
    service = (request.args.get('service') or 'both').lower()
    if service not in ('radarr', 'sonarr', 'both'):
        return jsonify({'ok': False, 'error': 'service must be radarr, sonarr or both'}), 400
    services = ('radarr', 'sonarr') if service == 'both' else (service,)
    fixed = verify_and_fix_labels(services)
    return jsonify({'ok': True, 'service': service, 'fixed_count': len(fixed), 'fixed': fixed}), 200

# Compare files on disk in MOVIES_LIBRARY against Radarr's tracked
# movieFile.path values. Anything on disk that Radarr isn't tracking is
# an orphan (duplicate imports, old files Radarr replaced but didn't
# delete, manual downloads that never got imported, etc).
#
# Default: dry-run — returns the list, no deletions. Pass ?delete=1 to
# actually remove. Extremely destructive; require explicit opt-in.
@app.route('/orphan-scan', methods=['POST', 'GET'])
def orphan_scan():
    delete = request.args.get('delete', '').lower() in ('1', 'true', 'yes')
    if not RADARR_API_KEY:
        return jsonify({'ok': False, 'error': 'no RADARR_API_KEY'}), 400
    if not os.path.isdir(MOVIES_LIBRARY):
        return jsonify({'ok': False, 'error': f'MOVIES_LIBRARY not found: {MOVIES_LIBRARY}'}), 400
    try:
        r = requests.get(
            f'{RADARR_URL}/api/v3/movie',
            headers={'X-Api-Key': RADARR_API_KEY},
            timeout=30,
        )
        r.raise_for_status()
        # Collect the basename of every file Radarr currently tracks.
        # Container's view of the movie library differs from Radarr's
        # (bind mount at /media/movies vs host /mnt/user/... etc), so
        # matching on absolute paths won't work. Basename matching is
        # robust because movie release filenames are effectively unique.
        # tracked_names: basenames Radarr currently has as movieFile.
        # radarr_index: (title_words_set, year) so we can decide whether
        # an unknown-basename file corresponds to a Radarr-managed movie
        # (safe dupe to delete) vs an untracked movie (do NOT delete).
        tracked_names = set()
        radarr_index = []
        for m in r.json():
            mf = m.get('movieFile') or {}
            path = mf.get('path') or mf.get('relativePath') or ''
            if path:
                tracked_names.add(os.path.basename(path))
            title = (m.get('title') or '').lower()
            year = m.get('year')
            if title and year:
                words = {w for w in re.findall(r'[a-z0-9]+', title) if len(w) >= 3}
                if words:
                    radarr_index.append((words, year))
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Radarr fetch failed: {e}'}), 500

    def _classify(path, basename):
        # Sample files — safe to delete.
        low = path.lower()
        if 'sample' in low or basename.lower().startswith('sample'):
            return 'sample'
        # Dupe of a Radarr-managed movie — the movie has a tracked file
        # already, this basename is different, so it's an old copy.
        # Match by title-words + year.
        name_lower = basename.lower()
        year_m = re.search(r'(?<!\d)(19\d{2}|20\d{2})(?!\d)', name_lower)
        if year_m:
            file_year = int(year_m.group(1))
            file_words = set(re.findall(r'[a-z0-9]+', name_lower))
            for words, year in radarr_index:
                if abs(year - file_year) > 1:
                    continue
                if words.issubset(file_words):
                    return 'dupe'
        return 'untracked'

    # Cross-check against Deluge: any file basename that appears in an
    # active torrent's file list is presumed to be seeding. We skip those
    # to protect the seed. Basename comparison works even when the
    # movies-library and downloads paths don't line up (bind mounts,
    # separate filesystems, etc).
    seeding_basenames = set()
    try:
        deluge_login()
        # Ask Deluge specifically for `files` — the default helper only
        # returns lightweight fields.
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'files']],
                'id': 42,
            },
            timeout=15,
        )
        resp.raise_for_status()
        for h, info in (resp.json().get('result') or {}).items():
            n = info.get('name')
            if n:
                seeding_basenames.add(os.path.basename(n))
            for f in (info.get('files') or []):
                p = f.get('path') if isinstance(f, dict) else str(f)
                if p:
                    seeding_basenames.add(os.path.basename(p))
    except Exception as e:
        log.warning(f'orphan-scan: Deluge cross-check failed ({e}) — treating all dupes as seeding for safety')
        seeding_basenames = None  # sentinel: unknown, be cautious

    buckets = {'sample': [], 'dupe': [], 'dupe_seeding': [], 'untracked': [], 'untracked_seeding': []}
    video_exts = ('.mkv', '.mp4', '.avi', '.m4v', '.mov')
    for root, _, files in os.walk(MOVIES_LIBRARY):
        for f in files:
            if not f.lower().endswith(video_exts):
                continue
            if f in tracked_names:
                continue
            full = os.path.normpath(os.path.join(root, f))
            try:
                st = os.stat(full)
                size = st.st_size
                nlink = st.st_nlink
            except OSError:
                size = 0
                nlink = 1
            cat = _classify(full, f)
            # Reroute dupe → dupe_seeding when Deluge is still seeding a
            # torrent with this filename. nlink checks are useless on
            # Unraid's /mnt/user FUSE (always reports 1 through shfs), so
            # Deluge is the source of truth for what's actively serving.
            if cat in ('dupe', 'untracked'):
                if seeding_basenames is None or f in seeding_basenames:
                    cat = cat + '_seeding'
            buckets[cat].append({'path': full, 'size': size, 'nlink': nlink})

    # Which categories to actually delete. `mode` query param picks:
    #   samples   — only sample files
    #   dupes     — samples + confirmed dupes (Radarr-tracked movie's old copy)
    #   all       — everything (danger, includes untracked)
    mode = request.args.get('mode', 'dupes')
    to_delete_buckets = []
    if delete:
        if mode == 'samples':
            to_delete_buckets = ['sample']
        elif mode == 'dupes':
            to_delete_buckets = ['sample', 'dupe']
        elif mode == 'all':
            to_delete_buckets = ['sample', 'dupe', 'untracked']
        else:
            return jsonify({'ok': False, 'error': f'unknown mode: {mode}'}), 400

    deleted = skipped_playing = 0
    if delete:
        playing = stream_guard()
        for cat in to_delete_buckets:
            for o in buckets[cat]:
                if playing(o['path']):
                    skipped_playing += 1
                    continue
                try:
                    os.remove(o['path'])
                    deleted += 1
                    log.info(f'orphan-scan[{cat}]: removed {o["path"]}')
                except OSError as e:
                    log.warning(f'orphan-scan: failed to remove {o["path"]}: {e}')

    def _gb(items):
        return round(sum(i['size'] for i in items) / (1024**3), 2)

    return jsonify({
        'ok': True,
        'dry_run': not delete,
        'delete_mode': mode if delete else None,
        'tracked_count': len(tracked_names),
        'counts': {k: len(v) for k, v in buckets.items()},
        'sizes_gb': {k: _gb(v) for k, v in buckets.items()},
        'deleted': deleted,
        'skipped_playing': skipped_playing,
        'buckets': buckets,
    }), 200

# ── Deluge error scan + relink ───────────────────────────────────────────────
# A power outage leaves torrents in Deluge's 'Error' state: libtorrent hit a
# file error on resume (data half-written, or the file it expects is gone).
# Two distinct causes need two distinct fixes, and telling them apart matters
# because the fix for one is destructive if applied to the other:
#
#   a) data is still at save_path, libtorrent just gave up on it
#      → force_recheck. Re-hashes in place, moves nothing. Safe, idempotent.
#   b) data genuinely isn't at save_path but exists elsewhere under the
#      downloads tree → the save_path has to be re-pointed. Deluge's only
#      primitive for that is core.move_storage, which calls libtorrent with
#      move_flags=2 (dont_replace): files present at the destination win and
#      are kept, source files that do exist are MOVED (and the source copy
#      deleted). That's real I/O against real data, so it is opt-in.
#      core.set_torrent_options({'download_location': ...}) is NOT an
#      alternative — verified against Deluge's torrent.py, its setter only
#      stores the option and never touches existing data, so the torrent
#      would stay broken while looking reconfigured.
#
# Whether the data is at save_path is answered by Deluge itself via
# core.get_path_size (returns -1 for a nonexistent path) rather than by
# os.path.exists here, because this container does not necessarily have
# Deluge's download tree mounted.
#
# The *search* for a moved file needs local mounts, and the two containers do
# NOT agree on paths. Confirmed live against this Deluge instance: torrent
# save_paths are a mix of /data/Downloads/{Incomplete,Complete/*,Just4Seeding}
# and, for a large number of library-seeding torrents, /data/Media/TV Shows/…
# and /data/Media/Adult. Deluge's /data/Media/TV Shows is this container's
# /media/tv, so every path crossing the boundary has to be translated —
# DELUGE_PATH_MAP does that in both directions. Anything Deluge can see but
# this container has no mount for (e.g. /data/Media/Adult) simply isn't
# searchable and gets reported as missing rather than silently mishandled.
#
# Because library-seeding torrents seed the library files themselves, a
# relink is capable of MOVING LIBRARY MEDIA — which is the main reason
# relinking is opt-in and rechecking is not.

DELUGE_REPAIR_INTERVAL = int(os.environ.get('DELUGE_REPAIR_INTERVAL', '21600'))  # 6h
# Off by default: rechecks are automatic, relocations are reported and wait
# for a human. Set DELUGE_RELINK=1 to let the scheduler move storage too.
DELUGE_RELINK = os.environ.get('DELUGE_RELINK', '').lower() in ('1', 'true', 'yes')
DOWNLOADS_MOUNT = os.environ.get('DOWNLOADS_MOUNT', '/data/Downloads')
# deluge_path:local_path pairs, comma-separated.
DELUGE_PATH_MAP = [
    tuple(pair.split(':', 1))
    for pair in os.environ.get(
        'DELUGE_PATH_MAP',
        f'/data/Downloads:{DOWNLOADS_MOUNT},'
        '/data/Media/Movies:/media/movies,'
        '/data/Media/TV Shows:/media/tv,'
        '/data/Media/Music:/media/music',
    ).split(',')
    if ':' in pair
]

def _deluge_to_local(p):
    return _map_prefix(p, DELUGE_PATH_MAP)

def _local_to_deluge(p):
    return _map_prefix(p, [(local, deluge) for deluge, local in DELUGE_PATH_MAP])

def deluge_force_recheck(torrent_hash):
    """core.force_recheck — re-verifies pieces against whatever is on disk.
    Deluge leaves a PAUSED torrent paused after a recheck; callers pause first."""
    resp = session.post(
        f'{DELUGE_URL}/json',
        json={'method': 'core.force_recheck', 'params': [[torrent_hash]], 'id': 61},
        timeout=30,
    )
    resp.raise_for_status()
    log.info(f'Forced recheck of {torrent_hash}')

def deluge_pause_torrent(torrent_hash):
    resp = session.post(f'{DELUGE_URL}/json',
        json={'method': 'core.pause_torrent', 'params': [[torrent_hash]], 'id': 63}, timeout=30)
    resp.raise_for_status()

def deluge_resume_torrent(torrent_hash):
    resp = session.post(f'{DELUGE_URL}/json',
        json={'method': 'core.resume_torrent', 'params': [[torrent_hash]], 'id': 64}, timeout=30)
    resp.raise_for_status()

def _deluge_path_exists(path):
    """True/False from Deluge's own filesystem view; None if we couldn't ask.
    core.get_path_size returns -1 when the path is inaccessible — which per
    Deluge's own docstring means non-existent OR insufficient privileges, so a
    permissions problem reads as 'data missing' here and sends the torrent
    down the search branch. Harmless while relinking is opt-in; worth
    remembering if a torrent is reported missing whose data is plainly there."""
    try:
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.get_path_size', 'params': [path], 'id': 62},
            timeout=30,
        )
        resp.raise_for_status()
        size = resp.json().get('result')
        return None if size is None else size >= 0
    except Exception as e:
        log.warning(f'get_path_size({path}) failed: {e}')
        return None

def _search_roots():
    """Local (this container's) roots to search, derived from the mounts we
    actually have. Deluge paths we can't see are skipped."""
    return [local for _, local in DELUGE_PATH_MAP if os.path.isdir(local)]

def _find_torrent_data(torrent_name, roots=None):
    """Locate a torrent's data by name. Returns a LOCAL path, or None.

    Exact stem match first (Deluge names the file/folder after the torrent,
    so this is the real case). The fuzzy fallback is gated on a long name
    because _torrent_name_matches_file is substring-both-ways and a short
    name would happily match a whole season folder.
    ponytail: linear os.walk of the mounted roots, fine at homelab scale and
    only runs for torrents already in Error; index it if that stops holding."""
    stem = _strip_release_ext(torrent_name.lower())
    fuzzy_hit = None
    for root in (roots if roots is not None else _search_roots()):
        for dirpath, dirnames, filenames in os.walk(root):
            for entry in list(dirnames) + list(filenames):
                if _strip_release_ext(entry.lower()) == stem:
                    return os.path.join(dirpath, entry)
                if (fuzzy_hit is None and len(stem) >= 20
                        and _torrent_name_matches_file(torrent_name, entry)):
                    fuzzy_hit = os.path.join(dirpath, entry)
    return fuzzy_hit

# A torrent whose data is genuinely gone stays broken until a human deals
# with it, and the scheduler re-sees it every 6 hours. Report each
# (hash, outcome) to the digest once per process so the review queue doesn't
# fill up with the same handful of entries four times a day.
_reported_deluge_errors = set()

def _report_once(key, category, summary, dry_run=False):
    if dry_run or key in _reported_deluge_errors:
        return  # a dry-run inspection shouldn't post to the review queue
    _reported_deluge_errors.add(key)
    record_activity(category, summary)

_repair_rechecked = set()  # hashes this process paused + rechecked, awaiting resume decision

# ── Restore files an *arr moved out of a live torrent ───────────────────────
# Sonarr/Radarr imports run with importMode 'copy' now, but older untracked
# imports (Auto mode MOVES when the *arr has no tracked download) pulled files
# out of torrent folders. The *arr history event downloadFolderImported
# (eventType 3) records droppedPath (torrent file) and importedPath (library),
# so we hardlink the library file back. Needs ONE mount over the whole share
# (RELINK_DATA_ROOT) because hardlinks cannot cross mount points (EXDEV).
RELINK_DATA_ROOT = os.environ.get('RELINK_DATA_ROOT', '/srv/data')
RESTORE_MOVED_FILES = os.environ.get('RESTORE_MOVED_FILES', '1').lower() not in ('0', 'false', 'no', 'off')
RESTORE_MOVED_INTERVAL = int(os.environ.get('RESTORE_MOVED_INTERVAL', '900'))
_restore_present = set()  # droppedPaths confirmed on disk this process; never re-stat'ed
_restore_warned = False
_restore_lock = threading.Lock()


def _relink_path(p):
    """Map an *arr/Deluge '/data/X' path under RELINK_DATA_ROOT; None if not mappable."""
    if not isinstance(p, str) or not p.startswith('/data/'):
        return None
    rel = posixpath.normpath(p[len('/data/'):])
    if rel in ('.', '') or rel == '..' or rel.startswith('../'):
        return None
    return os.path.join(RELINK_DATA_ROOT, rel)


def _fetch_import_events(label, url, key, cutoff, untracked_only):
    """downloadFolderImported events newer than cutoff whose droppedPath is in /data/Downloads/."""
    out, page = [], 1
    while page <= 200:
        r = requests.get(
            f'{url}/api/v3/history',
            headers={'X-Api-Key': key},
            params={'eventType': 3, 'pageSize': 1000, 'page': page,
                    'sortKey': 'date', 'sortDirection': 'descending'},
            timeout=60,
        )
        r.raise_for_status()
        body = r.json() or {}
        records = body.get('records') or []
        if not records:
            break
        older = False
        for rec in records:
            try:
                when = datetime.fromisoformat(str(rec.get('date')).replace('Z', '+00:00'))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
            except ValueError:
                when = None
            if when is not None and when < cutoff:
                older = True
                continue
            data = rec.get('data') or {}
            dropped, imported = data.get('droppedPath'), data.get('importedPath')
            if not (isinstance(dropped, str) and dropped.startswith('/data/Downloads/') and imported):
                continue
            if untracked_only and rec.get('downloadId'):
                continue
            out.append({'dropped': dropped, 'imported': imported, 'source': label})
        if older or page * 1000 >= (body.get('totalRecords') or 0):
            break
        page += 1
    return out


def restore_moved_files(dry_run=False, lookback_days=7, only_hashes=None, untracked_only=True):
    """Hardlink library files back into live torrents they were moved out of.
    Never copies, deletes, overwrites or renames. Disk I/O is limited to paths
    owned by a live torrent, so idle array disks are not spun up for nothing."""
    global _restore_warned
    if not RESTORE_MOVED_FILES:
        return {'ok': True, 'disabled': 'RESTORE_MOVED_FILES is off'}
    if not os.path.isdir(RELINK_DATA_ROOT):
        if not _restore_warned:
            _restore_warned = True
            log.warning(f'restore_moved_files disabled: RELINK_DATA_ROOT {RELINK_DATA_ROOT} is not a directory '
                        f'(mount /mnt/user/data there)')
        return {'ok': True, 'disabled': f'RELINK_DATA_ROOT {RELINK_DATA_ROOT} is not a directory'}
    with _restore_lock:
        return _restore_moved_files(dry_run, lookback_days, only_hashes, untracked_only)


def _restore_moved_files(dry_run, lookback_days, only_hashes, untracked_only):
    result = {'ok': True, 'dry_run': dry_run, 'restored': [], 'would_restore': [],
              'size_mismatch': [], 'source_missing': [], 'errors': []}
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    events = []
    for label, url, key in (('sonarr', SONARR_URL, SONARR_API_KEY), ('radarr', RADARR_URL, RADARR_API_KEY)):
        if not key:
            continue
        try:
            events += _fetch_import_events(label, url, key, cutoff, untracked_only)
        except Exception as e:
            log.error(f'restore_moved_files: {label} history fetch failed: {e}')
            result['errors'].append({'source': label, 'error': f'history fetch failed: {e}'})
    if not events:
        result['counts'] = {k: len(v) for k, v in result.items() if isinstance(v, list)}
        return result
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={'method': 'core.get_torrents_status',
                  'params': [{}, ['name', 'save_path', 'state', 'label', 'progress']], 'id': 65},
            timeout=30,
        )
        resp.raise_for_status()
        torrents = resp.json().get('result') or {}
    except Exception as e:
        log.error(f'restore_moved_files: Deluge fetch failed: {e}')
        result['ok'] = False
        result['errors'].append({'error': f'deluge fetch failed: {e}'})
        return result

    roots = []  # (root, hash, info) for live torrents we may touch
    for h, info in torrents.items():
        if only_hashes is not None and h not in only_hashes:
            continue
        sp, nm = info.get('save_path') or '', info.get('name') or ''
        if not sp or not nm or is_library_path(sp):
            continue
        roots.append((posixpath.normpath(sp + '/' + nm), h, info))

    # Group droppedPaths by owning torrent: pure string matching, no disk I/O.
    owned, seen = {}, set()
    for ev in events:
        d = ev['dropped']
        if d in seen or d in _restore_present:
            continue
        seen.add(d)
        best = None
        for root, h, _info in roots:
            if (d == root or d.startswith(root + '/')) and (best is None or len(root) > len(best[0])):
                best = (root, h)
        if best:
            owned.setdefault(best[1], []).append(ev)

    for h, evs in owned.items():
        info = torrents[h]
        name = info.get('name') or ''
        missing = []
        for ev in evs:
            dst = _relink_path(ev['dropped'])
            if dst is None:
                continue
            try:
                if os.path.exists(dst):
                    _restore_present.add(ev['dropped'])
                    continue
            except OSError as e:
                result['errors'].append({'hash': h, 'dropped': ev['dropped'], 'error': str(e)})
                continue
            missing.append((ev, dst))
        if not missing:
            continue
        try:
            fr = session.post(
                f'{DELUGE_URL}/json',
                json={'method': 'core.get_torrent_status', 'params': [h, ['files']], 'id': 66},
                timeout=30,
            )
            fr.raise_for_status()
            files = (fr.json().get('result') or {}).get('files') or []
        except Exception as e:
            result['errors'].append({'hash': h, 'name': name, 'error': f'file list failed: {e}'})
            continue
        sizes = {posixpath.normpath((info.get('save_path') or '') + '/' + f.get('path', '')): f.get('size')
                 for f in files}
        n_restored = 0
        for ev, dst in missing:
            want = sizes.get(posixpath.normpath(ev['dropped']))
            src = _relink_path(ev['imported'])
            entry = {'hash': h, 'name': name, 'dropped': ev['dropped'], 'imported': ev['imported']}
            if want is None or src is None:
                continue
            try:
                have = os.stat(src).st_size
            except FileNotFoundError:
                result['source_missing'].append(entry)
                continue
            except OSError as e:
                result['errors'].append({**entry, 'error': str(e)})
                continue
            if have != want:
                result['size_mismatch'].append({**entry, 'have': have, 'want': want})
                continue
            if dry_run:
                result['would_restore'].append(entry)
                continue
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.link(src, dst)
            except FileExistsError:
                _restore_present.add(ev['dropped'])
                continue
            except OSError as e:
                result['errors'].append({**entry, 'error': str(e)})
                continue
            _restore_present.add(ev['dropped'])
            result['restored'].append(entry)
            n_restored += 1
        if n_restored:
            if info.get('state') == 'Error':
                try:
                    deluge_pause_torrent(h)
                    deluge_force_recheck(h)
                    _repair_rechecked.add(h)
                except Exception as e:
                    result['errors'].append({'hash': h, 'name': name, 'error': f'pause/recheck failed: {e}'})
            elif info.get('state') in ('Queued', 'Paused', 'Downloading') and (info.get('progress') or 0) < 100:
                # Deluge already wrote these files off (0% after a rejected
                # fastresume). Without a recheck it would re-download every
                # piece over the restored hardlink. Recheck keeps the state.
                try:
                    deluge_force_recheck(h)
                except Exception as e:
                    result['errors'].append({'hash': h, 'name': name, 'error': f'recheck failed: {e}'})
            record_activity('deluge-restore', f'Restored {n_restored} moved file(s) into "{name}" by hardlink from the library')

    result['counts'] = {k: len(v) for k, v in result.items() if isinstance(v, list)}
    if any(result['counts'].values()):
        log.info(f'restore_moved_files: {result["counts"]}')
    return result


def restore_moved_scheduler():
    while True:
        try:
            restore_moved_files()
        except Exception as e:
            log.error(f'restore_moved_scheduler error: {e}')
        time.sleep(RESTORE_MOVED_INTERVAL)


# ── Seedbox pulls: finish each import as a move ─────────────────────────────
# dr/grab-sync.sh pulls every finished seedbox download into Complete/seedbox/<release>. The arrs see the
# seedbox as a torrent client, so they import by hardlink (or by copy across array disks) and never move;
# the pull would keep a second name or a second copy of each library file. The pull has no seeding
# obligation (the seedbox seeds), so once the arr has imported a release the leftover goes and the end state
# equals a move. A video counts as imported only on arr evidence (see _seedbox_video_class); anything the
# arr has not proven is kept. Removal is os.unlink / os.rmdir inside the child only, never recursive, never
# through a symlink, never a Media path.
def _flag(name, default):
    return (os.environ.get(name, default) or '').strip().lower() not in ('0', 'false', 'no', 'off', '')


SEEDBOX_PULL_MOVE = _flag('SEEDBOX_PULL_MOVE', '1')
SEEDBOX_PULL_MOVE_DRYRUN = _flag('SEEDBOX_PULL_MOVE_DRYRUN', '0')
SEEDBOX_PULL_DIR = os.environ.get('SEEDBOX_PULL_DIR') or posixpath.join(DOWNLOADS_MOUNT, 'Complete', 'seedbox')
SEEDBOX_PULL_MIN_AGE_MIN = int(os.environ.get('SEEDBOX_PULL_MIN_AGE_MIN', '60'))
SEEDBOX_PULL_INTERVAL = int(os.environ.get('SEEDBOX_PULL_INTERVAL', '900'))
SEEDBOX_PULL_LOOKBACK_DAYS = int(os.environ.get('SEEDBOX_PULL_LOOKBACK_DAYS', '30'))
SEEDBOX_PULL_UNIMPORTED_HOURS = int(os.environ.get('SEEDBOX_PULL_UNIMPORTED_HOURS', '24'))
_seedbox_reported = set()  # child names already reported as pull-not-imported this process (one note each)


def _parse_arr_date(s):
    try:
        when = datetime.fromisoformat(str(s).replace('Z', '+00:00'))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _seedbox_history(cutoff):
    """({normalized droppedPath: [event]}, {(who, item id): [dates]}) from downloadFolderImported history since
    cutoff, Radarr and Sonarr. Raises on any lookup error: the pass then keeps everything."""
    by_path, by_item = {}, {}
    for who, url, key in (('Radarr', RADARR_URL, RADARR_API_KEY), ('Sonarr', SONARR_URL, SONARR_API_KEY)):
        if not key:
            continue
        page = 1
        while page <= 100:
            r = requests.get(f'{url}/api/v3/history', headers={'X-Api-Key': key},
                             params={'eventType': 3, 'pageSize': 1000, 'page': page,
                                     'sortKey': 'date', 'sortDirection': 'descending'}, timeout=60)
            r.raise_for_status()
            body = r.json() or {}
            records = body.get('records') or []
            older = False
            for rec in records:
                when = _parse_arr_date(rec.get('date'))
                if when is not None and when < cutoff:
                    older = True
                    continue
                item = rec.get('movieId') if who == 'Radarr' else rec.get('episodeId')
                data = rec.get('data') or {}
                dropped, imported = data.get('droppedPath'), data.get('importedPath')
                if item is None or when is None:
                    continue
                by_item.setdefault((who, item), []).append(when)
                if isinstance(dropped, str) and dropped and isinstance(imported, str) and imported:
                    by_path.setdefault(posixpath.normpath(dropped), []).append(
                        {'who': who, 'item': item, 'imported': posixpath.normpath(imported), 'date': when})
            if older or not records or page * 1000 >= (body.get('totalRecords') or 0):
                break
            page += 1
    return by_path, by_item


def _seedbox_current_path(who, item, cache):
    """The arr's current file path (arr side) for a movie / episode; None when it has none. Raises on API errors."""
    k = (who, item)
    if k not in cache:
        url, key = (RADARR_URL, RADARR_API_KEY) if who == 'Radarr' else (SONARR_URL, SONARR_API_KEY)
        hdr = {'X-Api-Key': key}
        path = None
        if who == 'Radarr':
            r = requests.get(f'{url}/api/v3/movie/{item}', headers=hdr, timeout=30)
            r.raise_for_status()
            mv = r.json() or {}
            if mv.get('hasFile'):
                path = (mv.get('movieFile') or {}).get('path')
        else:
            r = requests.get(f'{url}/api/v3/episode/{item}', headers=hdr, timeout=30)
            r.raise_for_status()
            ep = r.json() or {}
            if ep.get('hasFile'):
                path = (ep.get('episodeFile') or {}).get('path')
                if not path and ep.get('episodeFileId'):
                    r2 = requests.get(f'{url}/api/v3/episodefile/{ep["episodeFileId"]}', headers=hdr, timeout=30)
                    r2.raise_for_status()
                    path = (r2.json() or {}).get('path')
        cache[k] = posixpath.normpath(path) if isinstance(path, str) and path else None
    return cache[k]


def _seedbox_event_class(ev, hist, now, min_age_s, cache, size=None):
    """'current', 'superseded', 'young' or 'none' for one import event. current: the arr's current file for the
    item is the imported file, present (with `size` when given). superseded: a later import of the item replaced it
    and the item has a file now."""
    _by_path, by_item = hist
    if (now - ev['date']).total_seconds() < min_age_s:
        return 'young'
    cur = _seedbox_current_path(ev['who'], ev['item'], cache)
    if not cur:
        return 'none'
    cur_local = _deluge_to_local(cur)
    if not cur_local or not os.path.isfile(cur_local):
        return 'none'
    if cur == ev['imported']:
        try:
            same = size is None or os.stat(cur_local).st_size == size
        except OSError:
            same = False
        return 'current' if same else 'none'
    if any(d > ev['date'] for d in by_item.get((ev['who'], ev['item']), [])):
        return 'superseded'
    return 'none'


def _seedbox_video_class(local_path, size, hist, now, min_age_s, cache):
    """(class, media_dir) for one pulled video. class: 'current', 'superseded', 'young' (imported, but under the
    minimum age) or 'none'. media_dir is the local Media folder of the matched import (for subtitle matching)."""
    events = hist[0].get(posixpath.normpath(_local_to_deluge(local_path)))
    if not events:
        return 'none', None
    young = False
    for ev in sorted(events, key=lambda e: e['date'], reverse=True):
        c = _seedbox_event_class(ev, hist, now, min_age_s, cache, size)
        if c == 'young':
            young = True
        elif c != 'none':
            return c, os.path.dirname(_deluge_to_local(ev['imported']))
    return ('young' if young else 'none'), None


_ARCHIVE_RE = re.compile(r'(?i)\.(rar|r\d{2,3}|\d{3}|zip|7z)$')


def _seedbox_archive_class(child_path, hist, now, min_age_s, cache):
    """Class of an archive-only child (unpackerr deletes the extracted file after the import): 'young' if any
    import event under the folder is young, 'none' when there is no event or one is not current/superseded,
    else 'imported'."""
    prefix = posixpath.normpath(_local_to_deluge(child_path)) + '/'
    events = [e for k, evs in hist[0].items() if k.startswith(prefix) for e in evs]
    if not events:
        return 'none'
    classes = [_seedbox_event_class(e, hist, now, min_age_s, cache) for e in events]
    if 'young' in classes:
        return 'young'
    return 'imported' if all(c in ('current', 'superseded') for c in classes) else 'none'


def _seedbox_scan(path):
    """Everything under one child, never following a symlink: (files, dirs, newest_mtime, odd).
    files: [(abs, rel, size, kind)] kind 'file' or 'link'; dirs: [abs]; odd: True for a device, fifo or socket."""
    files, dirs, newest, odd = [], [], 0.0, False
    st = os.lstat(path)
    newest = max(st.st_mtime, st.st_ctime)  # local arrival: rsync -t keeps the seedbox's mtimes, rename/create set ctime
    if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return [(path, os.path.basename(path), st.st_size, 'link' if stat.S_ISLNK(st.st_mode) else 'file')], [], newest, False
    stack = [(path, '')]
    while stack:
        d, rel = stack.pop()
        dirs.append(d)
        with os.scandir(d) as it:
            for e in it:
                p, r = os.path.join(d, e.name), (rel + '/' + e.name if rel else e.name)
                s = os.lstat(p)
                newest = max(newest, s.st_mtime, s.st_ctime)
                if stat.S_ISLNK(s.st_mode):
                    files.append((p, r, 0, 'link'))
                elif stat.S_ISDIR(s.st_mode):
                    stack.append((p, r))
                elif stat.S_ISREG(s.st_mode):
                    files.append((p, r, s.st_size, 'file'))
                else:
                    odd = True
    return files, dirs, newest, odd


def _seedbox_sub_present(sub_path, size, media_dirs):
    ext = os.path.splitext(sub_path)[1].lower()
    for d in media_dirs:
        try:
            with os.scandir(d) as it:
                for e in it:
                    if (e.name.lower().endswith(ext) and e.is_file(follow_symlinks=False)
                            and e.stat(follow_symlinks=False).st_size == size):
                        return True
        except OSError:
            continue
    return False


def _seedbox_report_unimported(name, signal='pull-not-imported'):
    if (name, signal) in _seedbox_reported:
        return
    _seedbox_reported.add((name, signal))
    arr_health._escalate('tiering-move', 'needs-a-person', signal, 'seedbox pull held', 'seedbox_pull_move')


def _seedbox_unsafe_root(root):
    """True when the pull dir is not a plain directory outside the library (never delete near Media)."""
    try:
        if os.path.islink(root) or not os.path.isdir(root):
            return True
    except OSError:
        return True
    real = os.path.realpath(root)
    return any(episode_retention.under_media(p) for p in (_local_to_deluge(root), _local_to_deluge(real)))


def seedbox_pull_move(dry_run=None, now=None):
    """One pass over the children of SEEDBOX_PULL_DIR: remove each whose videos the arr has all imported (see the
    header above). Returns a counts dict; never raises."""
    dry_run = SEEDBOX_PULL_MOVE_DRYRUN if dry_run is None else dry_run
    out = {'dry_run': dry_run, 'children': 0, 'removed': 0, 'would_remove': 0, 'held': 0, 'young': 0,
           'not_imported': 0, 'bytes': 0}
    root = SEEDBOX_PULL_DIR
    try:
        if not os.path.isdir(root):
            out['skipped'] = 'no pull dir'
            return out
        if _seedbox_unsafe_root(root):
            out['skipped'] = 'pull dir unsafe'
            log.warning('seedbox pull move: the pull dir is a link, missing or under Media; not touching it')
            return out
        now_dt = now or datetime.now(timezone.utc)
        min_age_s = SEEDBOX_PULL_MIN_AGE_MIN * 60
        names = sorted(n for n in os.listdir(root) if not n.startswith('.'))
        out['children'] = len(names)
        if not names:
            return out
        if not (RADARR_API_KEY or SONARR_API_KEY):
            out['skipped'] = 'no arr keys'
            return out
        hist, cache = None, {}
        for name in names:
            path = os.path.join(root, name)
            try:
                if os.path.islink(path) or os.path.realpath(path) != os.path.join(os.path.realpath(root), name):
                    out['held'] += 1
                    continue
                files, dirs, newest, odd = _seedbox_scan(path)
                if odd or now_dt.timestamp() - newest < min_age_s:
                    out['young' if not odd else 'held'] += 1
                    continue
                age_h = (now_dt.timestamp() - newest) / 3600
                videos = [f for f in files if f[3] == 'file' and episode_retention.is_main_video(f[1])]
                subs = [f for f in files if f[3] == 'file' and episode_retention.is_subtitle(f[1])]
                if files and not videos:
                    archives = [f for f in files if f[3] == 'file' and _ARCHIVE_RE.search(f[1])]
                    ac = 'none'
                    if archives:
                        if hist is None:
                            hist = _seedbox_history(now_dt - timedelta(days=SEEDBOX_PULL_LOOKBACK_DAYS))
                        ac = _seedbox_archive_class(path, hist, now_dt, min_age_s, cache)
                    if ac == 'young':
                        out['young'] += 1
                        continue
                    if ac != 'imported':
                        out['held'] += 1
                        out['not_imported'] += 1
                        if age_h >= SEEDBOX_PULL_UNIMPORTED_HOURS:
                            _seedbox_report_unimported(name)
                        continue
                classes, media_dirs = [], []
                if videos:
                    if hist is None:
                        hist = _seedbox_history(now_dt - timedelta(days=SEEDBOX_PULL_LOOKBACK_DAYS))
                    for p, rel, size, _k in videos:
                        c, mdir = _seedbox_video_class(p, size, hist, now_dt, min_age_s, cache)
                        classes.append(c)
                        if mdir:
                            media_dirs.append(mdir)
                if 'young' in classes:
                    out['young'] += 1
                    continue
                if videos and classes.count('none'):
                    out['held'] += 1
                    if classes.count('none') == len(classes):
                        out['not_imported'] += 1
                        if age_h >= SEEDBOX_PULL_UNIMPORTED_HOURS:
                            _seedbox_report_unimported(name)
                    elif age_h >= SEEDBOX_PULL_UNIMPORTED_HOURS:
                        _seedbox_report_unimported(name)  # some videos imported, some never: still stuck
                    continue
                # Subtitles must be in Media only when some video is the arr's current file; if every video was
                # superseded, the old release's subtitles are junk.
                if 'current' in classes and any(not _seedbox_sub_present(p, size, media_dirs) for p, _r, size, _k in subs):
                    out['held'] += 1
                    if age_h >= SEEDBOX_PULL_UNIMPORTED_HOURS:
                        _seedbox_report_unimported(name, 'pull-subtitle-not-in-media')
                    continue
                nbytes = sum(f[2] for f in files if f[3] == 'file')
                if dry_run:
                    out['would_remove'] += 1
                    out['bytes'] += nbytes
                    log.info(f'seedbox pull move (dry run): would remove 1 pull ({len(files)} files, {nbytes} bytes, '
                             f'{classes.count("superseded")} superseded)')
                    continue
                if os.path.isfile(path) or os.path.islink(path):
                    os.unlink(path)
                else:
                    for p, _r, _s, _k in files:
                        os.unlink(p)
                    for d in sorted(dirs, key=len, reverse=True):
                        os.rmdir(d)
                out['removed'] += 1
                out['bytes'] += nbytes
                log_removal('seedbox_pull_moved', None, None, 'imported by the arr',
                            {'videos': len(videos), 'superseded': classes.count('superseded'), 'subtitles': len(subs),
                             'junk': len(files) - len(videos) - len(subs), 'dirs': len(dirs), 'bytes': nbytes})
            except Exception as e:
                out['held'] += 1
                log.warning(f'seedbox pull move: one pull kept ({type(e).__name__})')
                if hist is None and isinstance(e, requests.RequestException):
                    out['error'] = type(e).__name__
                    break
    except Exception as e:
        out['error'] = type(e).__name__
        log.warning(f'seedbox pull move failed ({type(e).__name__})')
    if out['removed'] or out['not_imported']:
        log.info(f"seedbox pull move: {out['removed']} removed ({out['bytes']} bytes), {out['held']} held, "
                 f"{out['young']} too young, {out['not_imported']} not imported")
    return out


def seedbox_pull_scheduler():
    if not SEEDBOX_PULL_MOVE:
        log.info('Seedbox pull move off (SEEDBOX_PULL_MOVE=0)')
        return
    time.sleep(300)
    while True:
        seedbox_pull_move()
        time.sleep(max(60, SEEDBOX_PULL_INTERVAL))


# torrent_error (SHADOW ONLY): after deluge_error_repair has done its rules action and filed its hand-off report,
# the model picks from a fixed menu and the answer is only logged. TORRENT_ERROR_LLM_MAX new questions a run
# (default 10; answers are cached 24 h, so the hourly run does not re-ask the same torrent).
TORRENT_ERROR_LLM_MAX_DEFAULT = 10


def _torrent_error_llm_max():
    try:
        return max(0, int(os.environ.get('TORRENT_ERROR_LLM_MAX') or TORRENT_ERROR_LLM_MAX_DEFAULT))
    except ValueError:
        return TORRENT_ERROR_LLM_MAX_DEFAULT


def _torrent_error_facts(case, info, rules_action='ask', **extra):
    """Facts only, no names or paths. Unknown values stay None."""
    def num(v, div=1.0):
        return round(v / div, 1) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    added = info.get('time_added')
    age = (time.time() - added) / 86400.0 if isinstance(added, (int, float)) and added > 0 else None
    facts = {'case': case, 'rules_action': rules_action, 'state': info.get('state'),
             'progress': num(info.get('progress')), 'seeded_days': num(info.get('seeding_time'), 86400.0),
             'age_days': num(age), 'tracker_status': (str(info.get('tracker_status') or '')[:80] or None)}
    facts.update(extra)
    return facts


def _torrent_error_queue(llm_state, dry_run, case, info, **extra):
    """Note a hand-off for the model; deluge_error_repair asks them all after its loop, off its own thread."""
    if not dry_run and llm_state is not None and _llm_mode('torrent_error') != 'off':
        llm_state.setdefault('queue', []).append((case, dict(info), extra))


def _torrent_error_shadow(llm_state, dry_run, case, info, **extra):
    """Ask the model what to do with a torrent the rules handed to a person; log only, never act on it.
    Call it AFTER the rules action and its report. Never raises."""
    try:
        if dry_run or llm_state is None or _llm_mode('torrent_error') == 'off':
            return
        if llm_state['asked'] >= _torrent_error_llm_max():
            return
        llm_state['asked'] += 1
        qinfo = {}
        # TODO(enforce): wiring the answer into the repair is out of scope. In enforce mode this still only logs.
        _llm_advise('torrent_error', _torrent_error_facts(case, info, **extra), 'ask', qinfo)
        if qinfo.get('layer') == 'cache':
            llm_state['asked'] -= 1  # a cached answer is not a new question
    except Exception as e:  # noqa: BLE001
        log.warning(f'[llm] torrent_error shadow failed: {e}')


def deluge_error_repair(dry_run=False, relink=None):
    """Scan Deluge for errored torrents and self-heal what's safe to heal."""
    if relink is None:
        relink = DELUGE_RELINK
    result = {'ok': True, 'dry_run': dry_run, 'relink': relink,
              'rechecked': [], 'relink_candidates': [], 'missing': [], 'errors': [],
              'library': [], 'resumed': [], 'library_match': []}
    llm_state = {'asked': 0, 'queue': []}
    try:
        deluge_login()
        resp = session.post(
            f'{DELUGE_URL}/json',
            json={
                'method': 'core.get_torrents_status',
                'params': [{}, ['name', 'state', 'message', 'save_path', 'label', 'progress',
                            'time_added', 'seeding_time', 'tracker_status']],
                'id': 60,
            },
            timeout=30,
        )
        resp.raise_for_status()
        torrents = resp.json().get('result') or {}
    except Exception as e:
        log.error(f'Deluge error scan failed: {e}')
        return {'ok': False, 'error': str(e)}

    # Resume pass: handle torrents we previously paused + rechecked
    for h in list(_repair_rechecked):
        if h not in torrents:
            _repair_rechecked.discard(h)
            continue
        info = torrents[h]
        name = info.get('name', '')
        state = info.get('state')
        progress = info.get('progress') or 0.0
        save_path = info.get('save_path') or ''
        if state == 'Checking':
            continue  # still checking, leave it in the set
        if state == 'Paused' and progress >= 100.0:
            if not is_library_path(save_path):
                if dry_run:
                    continue  # dry run: no resume, no activity, keep the hash
                try:
                    deluge_resume_torrent(h)
                except Exception as e:
                    entry = {'hash': h, 'name': name}
                    entry['action'] = f'resume FAILED: {e}'
                    result['errors'].append(entry)
                    continue  # keep hash in set
                record_activity('deluge-repair-resumed', f'Recheck of "{name}" reached 100% -- resumed')
                result['resumed'].append({'hash': h, 'name': name})
                _repair_rechecked.discard(h)
            else:
                # library path: never resume library torrents
                continue
        elif state == 'Paused' and progress < 100.0:
            if not dry_run:
                _report_once((h, 'partial'), 'deluge-error',
                             f'Errored torrent "{name}" rechecked to {progress}% -- left paused, needs a human')
                _torrent_error_queue(llm_state, dry_run, 'partial', info)
                _repair_rechecked.discard(h)
            # else dry_run: keep in set
        else:
            # any other state (Seeding, Downloading, Error) -> discard, do nothing
            if not dry_run:
                _repair_rechecked.discard(h)

    # Hardlink back files an *arr moved out of errored torrents, so the
    # present/recheck branch below sees them. Runs after the resume pass:
    # hashes it just paused + rechecked must not be examined with stale state.
    error_hashes = {h for h, i in torrents.items() if i.get('state') == 'Error'}
    if error_hashes:
        result['restore'] = restore_moved_files(dry_run=dry_run, lookback_days=90,
                                                only_hashes=error_hashes, untracked_only=False)

    for h, info in torrents.items():
        # Deluge sets state='Error' for torrent/file errors and puts the
        # detail in 'message'. Tracker problems surface in tracker_status
        # instead, so they don't land here.
        if info.get('state') != 'Error':
            continue
        if h in _repair_rechecked:
            continue  # restore_moved_files just paused + rechecked it
        name = info.get('name') or ''
        save_path = info.get('save_path') or ''
        entry = {'hash': h, 'name': name, 'save_path': save_path,
                 'message': info.get('message'), 'label': info.get('label')}
        # Library torrents: pause only, never recheck/resume/relink
        if is_library_path(save_path):
            if dry_run:
                entry['action'] = 'would pause (library save_path; never rechecked)'
            else:
                try:
                    deluge_pause_torrent(h)
                except Exception as e:
                    entry['action'] = f'library pause FAILED: {e}'
                    result['errors'].append(entry)
                    continue
                entry['action'] = 'paused (library save_path; not rechecked or resumed)'
            _report_once((h, 'library-error'), 'library-error',
                         f'Errored torrent "{name}" seeds from the library ({save_path}) -- paused, not rechecked or resumed; needs a human',
                         dry_run=dry_run)
            _torrent_error_queue(llm_state, dry_run, 'library_error', info, library_file_exists=True)
            result['library'].append(entry)
            continue
        present = _deluge_path_exists(os.path.join(save_path, name)) if save_path and name else None
        if present:
            if dry_run:
                entry['action'] = 'would pause + recheck'
            else:
                try:
                    deluge_pause_torrent(h)
                except Exception as e:
                    entry['action'] = f'pause FAILED, not rechecked: {e}'
                    result['errors'].append(entry)
                    continue
                try:
                    deluge_force_recheck(h)
                except Exception as e:
                    entry['action'] = f'recheck FAILED: {e}'
                    result['errors'].append(entry)
                    continue
                _repair_rechecked.add(h)
            entry['action'] = entry.get('action', 'paused + recheck')
            result['rechecked'].append(entry)
            continue
        if present is None:
            entry['action'] = 'skipped — could not determine whether data exists'
            result['errors'].append(entry)
            continue
        roots = _search_roots()
        found_local = _find_torrent_data(name, roots)
        if not found_local:
            entry['action'] = f'data not found in any searchable root {roots}'
            result['missing'].append(entry)
            _report_once((h, 'missing'), 'deluge-error',
                         f'Errored torrent "{name}" — data missing from {save_path} and not found in '
                         f'{", ".join(roots) or "(no roots mounted)"} ({info.get("message") or "no message"})',
                         dry_run=dry_run)
            _torrent_error_queue(llm_state, dry_run, 'missing', info, library_file_exists=False)
            continue
        # Everything below crosses the container/Deluge namespace boundary:
        # found_local is this container's path, Deluge needs its own.
        found_deluge = _local_to_deluge(found_local)
        dest = os.path.dirname(found_deluge)
        entry['found_at'] = found_local
        entry['found_at_deluge'] = found_deluge
        entry['relink_dest'] = dest
        if is_library_path(found_deluge):
            entry['action'] = f'library-match: data found in the library at {found_deluge}; not relinking'
            result['library_match'].append(entry)
            _report_once((h, 'library-match'), 'deluge-error',
                         f'Errored torrent "{name}" -- library-match at {found_local}; not relinked, needs a human',
                         dry_run=dry_run)
            _torrent_error_queue(llm_state, dry_run, 'library_match', info, library_file_exists=True)
            continue
        # Never hand Deluge a path it can't see. This re-verifies the
        # translation against Deluge's own filesystem instead of trusting
        # DELUGE_PATH_MAP blindly — a wrong map here would move_storage a
        # torrent to a bogus location.
        if _deluge_path_exists(found_deluge) is not True:
            entry['action'] = (f'found at {found_local} but Deluge cannot see {found_deluge} — '
                               f'check DELUGE_PATH_MAP; not relinking')
            result['errors'].append(entry)
            continue
        if relink and not dry_run:
            try:
                # Re-point only. The recheck is left to the next pass: the
                # move is asynchronous (Deluge goes to state 'Moving'), and
                # by the next tick get_path_size will see the data at the new
                # save_path and take the safe recheck branch above.
                move_torrent_storage(h, dest)
                entry['action'] = f'relinked to {dest}; recheck on next pass'
                record_activity('deluge-error', f'Relinked errored torrent "{name}" to {dest}')
            except Exception as e:
                entry['action'] = f'relink FAILED: {e}'
                result['errors'].append(entry)
                continue
        else:
            entry['action'] = f'relink candidate (set DELUGE_RELINK=1 or POST ?relink=1) → {dest}'
            _report_once((h, 'relink-candidate'), 'deluge-error',
                         f'Errored torrent "{name}" — data found at {found_local}, relink not applied',
                         dry_run=dry_run)
            _torrent_error_queue(llm_state, dry_run, 'relink_candidate', info, library_file_exists=False)
        result['relink_candidates'].append(entry)

    if llm_state['queue']:
        q = llm_state.pop('queue')
        _run_llm_shadow('torrent_error', lambda: [_torrent_error_shadow(llm_state, False, c, i, **e) for c, i, e in q])
    counts = {k: len(v) for k, v in result.items() if isinstance(v, list)}
    result['counts'] = counts
    if any(counts.values()):
        log.info(f'Deluge error repair: {counts}')
    return result


# Manual trigger for the error scan (mirrors /run-dedup). Runs inline so you
# get the report back; dry_run=1 to look without rechecking, relink=1 to also
# move storage for torrents whose data was found elsewhere.
@app.route('/run-deluge-repair', methods=['POST', 'GET'])
def run_deluge_repair():
    dry_run = request.args.get('dry_run', '').lower() in ('1', 'true', 'yes')
    # Absent → inherit DELUGE_RELINK; present → explicit, so ?relink=0 can
    # force a no-relink run even once the env default is turned on.
    raw_relink = request.args.get('relink')
    relink = None if raw_relink is None else raw_relink.lower() in ('1', 'true', 'yes')
    return jsonify(deluge_error_repair(dry_run=dry_run, relink=relink)), 200


@app.route('/run-restore-moved', methods=['POST', 'GET'])
def run_restore_moved():
    dry_run = request.args.get('dry_run', '').lower() in ('1', 'true', 'yes')
    try:
        days = int(request.args.get('lookback_days', '7'))
    except ValueError:
        return jsonify({'ok': False, 'error': 'lookback_days must be an integer'}), 400
    return jsonify(restore_moved_files(dry_run=dry_run, lookback_days=days)), 200


# ── Library seed audit / episode retention (logic lives in its own modules) ──
# Both are read-only or dry-run by default: the audit never writes to Deluge,
# and retention only removes with EPISODE_RETENTION_APPLY=1 (via remove_torrent,
# so the HnR and library-seed guards still apply).
def _deluge_rpc(method, params):
    resp = session.post(f'{DELUGE_URL}/json', json={'method': method, 'params': params, 'id': 90},
                        timeout=DELUGE_BULK_TIMEOUT if method == 'core.get_torrents_status' else 30)
    resp.raise_for_status()
    return resp.json().get('result')


_reported_library_audit = set()


def _audit_findings_llm_max():
    try:
        return max(0, int(os.environ.get('AUDIT_FINDINGS_LLM_MAX') or 10))
    except ValueError:
        return 10


def _audit_findings_shadow(facts_rows):
    """audit_findings (SHADOW ONLY, free layers only): ask the model about each newly reported audit finding and
    log the answer next to the rules' action (ask). Facts are classes, counts and sizes only. Runs off-thread."""
    if not facts_rows or _llm_mode('audit_findings') == 'off':
        return
    cap, asked = _audit_findings_llm_max(), 0
    for facts in facts_rows:
        if asked >= cap:
            break
        qinfo = {}
        try:
            _llm_advise('audit_findings', facts, 'ask', qinfo)
        except Exception as e:  # noqa: BLE001
            log.warning(f'[llm] audit_findings failed: {e}')
            continue
        if qinfo.get('layer') != 'cache':
            asked += 1


def _audit_findings_queue(result):
    """Queue the shadow batch for a finished audit run (the notice has already been sent)."""
    rows = (result or {}).get('advice_facts') or []
    if rows and _llm_mode('audit_findings') != 'off':
        _run_llm_shadow('audit_findings', functools.partial(_audit_findings_shadow, rows))


def library_seed_audit(dry_run=False):
    deluge_login()
    r = library_audit.library_seed_audit(library_audit.fetch_torrents(_deluge_rpc), send_pushover,
                                         _reported_library_audit, dry_run=dry_run)
    _audit_findings_queue(r)
    return r


DOWNLOADS_AUDIT_STATE = os.environ.get('DOWNLOADS_AUDIT_STATE', '/data/downloads_audit_reported.json')
DOWNLOADS_AUDIT_INTERVAL = int(os.environ.get('DOWNLOADS_AUDIT_INTERVAL', '86400'))  # daily
DOWNLOADS_AUDIT_TIMEOUT = 180  # one all-torrent pull WITH files
_downloads_audit_last = [0.0]


def downloads_audit_run(dry_run=False):
    """Report-only (downloads_audit never deletes, moves or relabels). A dry
    run neither notifies nor touches the reported-state file."""
    deluge_login()
    resp = session.post(f'{DELUGE_URL}/json',
                        json={'method': 'core.get_torrents_status', 'params': [{}, downloads_audit.FIELDS], 'id': 91},
                        timeout=DOWNLOADS_AUDIT_TIMEOUT)
    resp.raise_for_status()
    torrents = resp.json().get('result') or {}
    reported = downloads_audit.load_reported(DOWNLOADS_AUDIT_STATE)
    r = downloads_audit.audit(torrents, _deluge_to_local(downloads_audit.DOWNLOADS_ROOT), _deluge_to_local,
                              send_pushover, reported, time.time(), dry_run=dry_run)
    if not dry_run:
        downloads_audit.save_reported(DOWNLOADS_AUDIT_STATE, reported)
        _audit_findings_queue(r)
    return r


def downloads_audit_tick(now=None):
    """Runs on the 6h maintenance tick but only once per DOWNLOADS_AUDIT_INTERVAL:
    the Downloads walk is the costly part."""
    now = time.time() if now is None else now
    if now - _downloads_audit_last[0] < DOWNLOADS_AUDIT_INTERVAL:
        return None
    r = downloads_audit_run()
    _downloads_audit_last[0] = now
    c = r['counts']
    log.info(f"Downloads audit: orphan files {c['orphan_files']} ({c['orphan_bytes'] / 1e9:.1f} GB), "
             f"single-link {c['single_link_torrents']} torrents ({c['single_link_bytes'] / 1e9:.1f} GB), "
             f"unlabeled {c['unlabeled']}, newly notified {len(r['notified'])}")
    return r


# ── Abandoned-files audit (abandoned_audit.py): report only. Compares the disk (Downloads + library roots) with
# Deluge, Plex, Radarr and Sonarr and lists what nobody owns. Deletes, moves and relabels nothing.
ABANDONED_AUDIT_INTERVAL = int(os.environ.get('ABANDONED_AUDIT_INTERVAL', '604800'))  # weekly; 0 = off
ABANDONED_AUDIT_STATE = os.environ.get('ABANDONED_AUDIT_STATE', '/data/abandoned_audit.json')
ABANDONED_AUDIT_ROOTS = [r.strip() for r in os.environ.get('ABANDONED_AUDIT_ROOTS', ','.join(LIBRARY_ROOTS)).split(',')
                         if r.strip()]
ABANDONED_AUDIT_TIMEOUT = 60      # per request: Plex, Radarr, Sonarr
ABANDONED_PLEX_PAGE = 500
_abandoned_audit_lock = threading.Lock()


def _abandoned_fetch_deluge():
    """Torrents with files, save_path mapped to local paths; None when Deluge cannot be read."""
    try:
        deluge_login()
        resp = session.post(f'{DELUGE_URL}/json',
                            json={'method': 'core.get_torrents_status', 'params': [{}, downloads_audit.FIELDS],
                                  'id': 92},
                            timeout=DOWNLOADS_AUDIT_TIMEOUT)
        resp.raise_for_status()
        torrents = resp.json().get('result')
        if not isinstance(torrents, dict):
            raise ValueError('no result')
        return {h: dict(t or {}, save_path=_deluge_to_local((t or {}).get('save_path') or '')) for h, t in torrents.items()}
    except Exception as e:  # noqa: BLE001
        log.warning(f'Abandoned audit: deluge source failed ({type(e).__name__})')
        return None


def _abandoned_fetch_plex():
    """Every Plex media part of the movie and show libraries as {path, size}, paths mapped to local; None on error.
    PLEX_SKIP_LIBRARIES is not applied: every section's files are owned, and leaving one out would flag its files.
    A page that comes back short of totalSize fails the whole source, so a partial list never flags files."""
    try:
        sections = (_plex_get('/library/sections', timeout=ABANDONED_AUDIT_TIMEOUT).get('MediaContainer') or {}
                    ).get('Directory') or []
        parts = []
        for sec in sections:
            kind = {'movie': 1, 'show': 4}.get(sec.get('type'))
            if kind is None:
                continue
            start = 0
            while True:
                mc = _plex_get(f"/library/sections/{sec['key']}/all",
                               {'type': kind, 'X-Plex-Container-Start': start,
                                'X-Plex-Container-Size': ABANDONED_PLEX_PAGE},
                               timeout=ABANDONED_AUDIT_TIMEOUT).get('MediaContainer') or {}
                items = mc.get('Metadata') or []
                for it in items:
                    for media in it.get('Media') or []:
                        for part in media.get('Part') or []:
                            if part.get('file'):
                                parts.append({'path': _translate_plex_path(part['file']), 'size': part.get('size') or 0})
                total = mc.get('totalSize')
                start += len(items)
                if total is None:
                    if len(items) < ABANDONED_PLEX_PAGE:
                        break
                elif start >= int(total):
                    break
                elif not items:
                    raise RuntimeError('plex page empty before totalSize')
        return parts
    except Exception as e:  # noqa: BLE001
        log.warning(f'Abandoned audit: plex source failed ({type(e).__name__})')
        return None


def _abandoned_arr_get(base, key, path, params=None):
    r = requests.get(f'{base}{path}', headers={'X-Api-Key': key}, params=params, timeout=ABANDONED_AUDIT_TIMEOUT)
    r.raise_for_status()
    return r.json()


def _abandoned_fetch_radarr():
    try:
        out = []
        for m in _abandoned_arr_get(RADARR_URL, RADARR_API_KEY, '/api/v3/movie'):
            if m.get('path'):
                out.append({'path': _deluge_to_local(m['path']), 'dir': True})   # movie folder
            mf = m.get('movieFile') or {}
            if mf.get('path'):
                out.append({'path': _deluge_to_local(mf['path']), 'size': mf.get('size') or 0})
        return out
    except Exception as e:  # noqa: BLE001
        log.warning(f'Abandoned audit: radarr source failed ({type(e).__name__})')
        return None


def _abandoned_fetch_sonarr():
    try:
        out = []
        for sr in _abandoned_arr_get(SONARR_URL, SONARR_API_KEY, '/api/v3/series'):
            if sr.get('path'):
                out.append({'path': _deluge_to_local(sr['path']), 'dir': True})   # series folder
            for ef in _abandoned_arr_get(SONARR_URL, SONARR_API_KEY, '/api/v3/episodefile', {'seriesId': sr['id']}):
                if ef.get('path'):
                    out.append({'path': _deluge_to_local(ef['path']), 'size': ef.get('size') or 0})
        return out
    except Exception as e:  # noqa: BLE001
        log.warning(f'Abandoned audit: sonarr source failed ({type(e).__name__})')
        return None


def abandoned_audit_load():
    try:
        with open(ABANDONED_AUDIT_STATE) as f:
            data = _json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def abandoned_audit_save(report):
    """Atomic write; never raises."""
    try:
        tmp = ABANDONED_AUDIT_STATE + '.tmp'
        with open(tmp, 'w') as f:
            _json.dump(report, f)
        os.replace(tmp, ABANDONED_AUDIT_STATE)
    except Exception as e:  # noqa: BLE001
        log.warning(f'Abandoned audit: could not save the report ({type(e).__name__})')


def abandoned_audit_run(dry_run=False):
    with _abandoned_audit_lock:
        downloads_root = _deluge_to_local(downloads_audit.DOWNLOADS_ROOT)
        roots = [_deluge_to_local(r) for r in ABANDONED_AUDIT_ROOTS]
        missing = [r for r in roots if not os.path.isdir(r)]
        roots = [r for r in roots if r not in missing]
        torrents = _abandoned_fetch_deluge()
        plex = _abandoned_fetch_plex()
        radarr = _abandoned_fetch_radarr()
        sonarr = _abandoned_fetch_sonarr()
        arr = None if radarr is None or sonarr is None else radarr + sonarr
        rows, walk_errors = abandoned_audit.walk([downloads_root] + roots)
        report = abandoned_audit.audit(
            rows, torrents, plex, arr, time.time(), downloads_root=downloads_root, library_roots=roots,
            walk_errors=walk_errors,
            arr_status={'radarr': 'ok' if radarr is not None else 'failed',
                        'sonarr': 'ok' if sonarr is not None else 'failed'})
        report['missing_root'] = missing
        report['dry_run'] = dry_run
        if not dry_run:
            abandoned_audit_save(report)
        return report


def abandoned_audit_tick(now=None):
    """Runs on the 6h maintenance tick but only once per ABANDONED_AUDIT_INTERVAL, measured from the finished_at in
    the saved report so a restart does not rerun it. 0 turns it off."""
    if ABANDONED_AUDIT_INTERVAL <= 0:
        return None
    now = time.time() if now is None else now
    prev = abandoned_audit_load() or {}
    done = prev.get('finished_at')
    if isinstance(done, (int, float)) and now - done < ABANDONED_AUDIT_INTERVAL:
        return None
    r = abandoned_audit_run()
    log.info(abandoned_audit.summary_line(r))
    return r


ARR_EXTRAS_TTL = 3600
_arr_extras_cache = {}  # who -> (fetched_at, set of extensions the *arr imports as extra files)


def _arr_imported_paths(torrent_hash):
    """{droppedPath: (importedPath, who)} from Radarr + Sonarr
    downloadFolderImported history for this torrent. None on ANY lookup
    error (callers keep the files)."""
    if not torrent_hash:
        return None
    out = {}
    for who, url, key in (('Radarr', RADARR_URL, RADARR_API_KEY), ('Sonarr', SONARR_URL, SONARR_API_KEY)):
        if not key:
            continue
        try:
            r = requests.get(
                f'{url}/api/v3/history',
                headers={'X-Api-Key': key},
                params={'downloadId': torrent_hash.upper(), 'pageSize': 1000},
                timeout=15,
            )
            r.raise_for_status()
            records = (r.json() or {}).get('records') or []
        except Exception as e:
            log.warning(f'{who} import-history lookup for {torrent_hash[:8]} failed ({e}); keeping files')
            return None
        for rec in records:
            if rec.get('eventType') != 'downloadFolderImported':
                continue
            data = rec.get('data') or {}
            dropped, imported = data.get('droppedPath'), data.get('importedPath')
            if isinstance(dropped, str) and isinstance(imported, str) and dropped and imported:
                out[posixpath.normpath(dropped)] = (imported, who)
    return out


def _arr_extra_exts(who):
    """Extensions the *arr copies alongside an import (Import Extra Files).
    Empty set when off or on any error, so subtitles are then kept."""
    now = time.time()
    hit = _arr_extras_cache.get(who)
    if hit and now - hit[0] < ARR_EXTRAS_TTL:
        return hit[1]
    url, key = (RADARR_URL, RADARR_API_KEY) if who == 'Radarr' else (SONARR_URL, SONARR_API_KEY)
    exts = set()
    try:
        r = requests.get(f'{url}/api/v3/config/mediamanagement', headers={'X-Api-Key': key}, timeout=15)
        r.raise_for_status()
        cfg = r.json() or {}
        if cfg.get('importExtraFiles'):
            exts = {'.' + e.strip().lstrip('.').lower()
                    for e in str(cfg.get('extraFileExtensions') or '').split(',') if e.strip()}
    except Exception as e:
        log.warning(f'{who} mediamanagement lookup failed ({e}); treating extra files as not imported')
        return set()
    _arr_extras_cache[who] = (now, exts)
    return exts


def _library_has_file(t):
    """True only when the library verifiably holds every video of the torrent,
    so deleting the torrent's data loses nothing. Each main video must be
    either hardlinked (nlink > 1) or copy-imported: a downloadFolderImported
    history record for this torrent's hash whose droppedPath is that file and
    whose importedPath (under /data/Media) exists on disk. Samples, bonus
    features and .nfo/.txt/images are disposable; subtitles count only when
    hardlinked or the importing *arr copies that extension as an extra file.
    At least one main video is required. Anything unreadable, unmapped or any
    failed lookup -> False (files are kept)."""
    save_path = t.get('save_path') or ''
    files = t.get('files') or []
    if not files:
        return False
    imported = None  # fetched lazily: only when some main video is a single-link copy
    importers = set()
    pending_subs = []
    have_main = False
    for f in files:
        rel = f.get('path') or ''
        p = posixpath.normpath(posixpath.join(save_path, rel))
        local = _deluge_to_local(p)
        if not local or not os.path.isfile(local):
            return False
        if os.stat(local).st_nlink >= 2:
            have_main = have_main or episode_retention.is_main_video(rel)
            continue
        if episode_retention.is_main_video(rel):
            if imported is None:
                imported = _arr_imported_paths(t.get('hash'))
                if imported is None:
                    return False
            hit = imported.get(p)
            if not hit or not episode_retention.under_media(hit[0]):
                return False
            dst = _deluge_to_local(hit[0])
            if not dst or not os.path.isfile(dst):
                return False
            importers.add(hit[1])
            have_main = True
        elif episode_retention.is_subtitle(rel):
            pending_subs.append(rel)
    if pending_subs:
        if not importers:
            return False
        exts = set().union(*(_arr_extra_exts(w) for w in importers))
        if any(posixpath.splitext(r)[1].lower() not in exts for r in pending_subs):
            return False
    return have_main


def episode_retention_run(env=None):
    deluge_login()
    torrents = _deluge_rpc('core.get_torrents_status', [{}, episode_retention.FIELDS]) or {}
    # "files" is the heavy field: fetched per hash, only for candidates that
    # already passed the age/seed checks.
    def fetch_files(h):
        return (_deluge_rpc('core.get_torrent_status', [h, ['files']]) or {}).get('files')
    return episode_retention.episode_retention(torrents, remove_torrent, _library_has_file, env=env,
                                               fetch_files=fetch_files)


def episode_retention_tick():
    """6h tick: run retention and leave ONE readable INFO line, so the
    dry-run plan can be checked from the container logs before APPLY=1."""
    r = episode_retention_run()
    acted = r['planned'] if r['dry_run'] else r['removed']
    names = ', '.join(f"{e['name']}{'' if e['remove_data'] else ' (keep data)'}" for e in acted) or '-'
    log.info(f"Episode retention {'dry-run' if r['dry_run'] else 'APPLY'}: "
             f"{'planned' if r['dry_run'] else 'removed'} {len(acted)}/{r['limit']}, "
             f"kept {r['kept']}, paused={r['paused']}, capped={r['capped']}, "
             f"errors={len(r['errors'])}: {names}")
    return r


@app.route('/library-seed-audit', methods=['GET'])
def library_seed_audit_route():
    # Report only: a GET never sends Pushover; the 6h tick does.
    return jsonify(library_seed_audit(dry_run=True)), 200


@app.route('/rar-library-scan', methods=['GET', 'POST'])
def rar_library_scan_route():
    """Library RAR sets no torrent owns, each with what would happen to it
    (unpack / delete / skip, see rar_set_action). The dry run only lists;
    POST ?apply=1 queues the unpack and delete sets (the worker decides again
    right before acting). Skip and error sets are listed, never queued."""
    apply = request.method == 'POST' and request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    try:
        sets = scan_library_rar_sets()
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 503
    rows, act_sets, cache = [], [], {}
    for rs in sets:
        try:
            size = sum(os.path.getsize(v) for v in rs['volumes'])
        except OSError:
            size = None
        dec = rar_set_action(rs, cache)
        if dec['action'] in ('unpack', 'delete'):
            act_sets.append(rs)
        rows.append({'first': rs['first'], 'volumes': len(rs['volumes']), 'size': size,
                     'action': dec['action'], 'reason': dec.get('reason'), 'arr': dec.get('arr')})
    queued = _queue_rar_sets(act_sets, 'library-scan') if apply else 0
    total = sum(r['size'] or 0 for r in rows)
    counts = {}
    for r in rows:
        counts[r['action']] = counts.get(r['action'], 0) + 1
    return jsonify({'ok': True, 'dry_run': not apply, 'count': len(rows), 'bytes': total,
                    'actions': counts, 'queued': queued, 'sets': rows}), 200


@app.route('/rar-pack-scan', methods=['GET', 'POST'])
def rar_pack_scan_route():
    """Library torrents holding RAR season packs, each with the episodes that
    would be extracted, whether SEEDING_DIR shares a filesystem with it, and
    the planned action. The dry run only lists. POST ?hash=<h>&apply=1 evicts
    that one torrent (see evict_library_rar_pack)."""
    apply = request.method == 'POST' and request.args.get('apply', '').lower() in ('1', 'true', 'yes')
    h = (request.args.get('hash') or '').strip().lower()
    if apply:
        if not h:
            return jsonify({'ok': False, 'error': 'apply needs ?hash=<torrent hash>'}), 400
        res = evict_library_rar_pack(h, dry_run=False)
        return jsonify(_rar_pack_json(res)), (200 if res.get('ok') else 409)
    try:
        deluge_login()
        torrents = get_all_torrents(['name', 'label', 'save_path', 'files'], force=True)
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 503
    cache, rows = {}, []
    for th, t in sorted((torrents or {}).items()):
        if h and th != h:
            continue
        if not is_library_path(t.get('save_path')):
            continue
        rels = [f.get('path') or '' for f in t.get('files') or [] if isinstance(f, dict)]
        if not rar_extract.has_rar_volumes(rels):
            continue
        rows.append(_rar_pack_json(evict_library_rar_pack(th, dry_run=True, info=t, cache=cache))['plan'])
    return jsonify({'ok': True, 'dry_run': True, 'count': len(rows),
                    'evictable': sum(1 for r in rows if r['action'] == 'evict'), 'torrents': rows}), 200


def _rar_pack_json(res):
    out = dict(res)
    plan = dict(res.get('plan') or {})
    plan['extract'] = [{'first': x['set']['first'], 'files': x['files'],
                        'episodes': [f'S{s:02d}E{e:02d}' for s, e in x['episodes']]}
                       for x in plan.get('extract') or []]
    out['plan'] = plan
    return out


@app.route('/rar-extract-queue', methods=['GET'])
def rar_extract_queue_route():
    with _rar_queue_lock:
        q = rar_extract.load_queue(RAR_QUEUE_PATH)
    return jsonify({'ok': True, 'count': len(q), 'queue': [
        {k: e.get(k) for k in ('first', 'source', 'added', 'attempts', 'status', 'error')} for e in q]}), 200


@app.route('/run-rar-extract', methods=['POST'])
def run_rar_extract_route():
    threading.Thread(target=process_rar_queue, daemon=True).start()
    return jsonify({'ok': True, 'started': True}), 202


@app.route('/downloads-audit', methods=['GET'])
def downloads_audit_route():
    # Report only: a GET never sends Pushover or records anything; the daily tick does.
    return jsonify(downloads_audit_run(dry_run=True)), 200


@app.route('/abandoned-audit', methods=['GET'])
def abandoned_audit_route():
    # Report only. GET returns the stored report; ?run=1 runs now and saves it; ?run=1&dry_run=1 saves nothing.
    if request.args.get('run', '').lower() in ('1', 'true', 'yes'):
        dry = request.args.get('dry_run', '').lower() in ('1', 'true', 'yes')
        return jsonify(abandoned_audit_run(dry_run=dry)), 200
    rep = abandoned_audit_load()
    if rep is None:
        return jsonify({'ok': False, 'error': 'no audit yet'}), 404
    return jsonify(rep), 200


TIERING_PAUSE_STATE_PATH = os.environ.get('TIERING_PAUSE_STATE_PATH', '/data/tiering_paused.json')
# A torrent the glacier mover paused is resumed by the next gate/pause/resume call once
# it has been paused this long (the mover crashed or lost the network mid-move).
TIERING_PAUSE_MAX_MIN = int(os.environ.get('TIERING_PAUSE_MAX_MIN', '360'))
_tiering_ledger_lock = threading.RLock()


def _tiering_ledger_load():
    try:
        with open(TIERING_PAUSE_STATE_PATH) as f:
            d = _json.load(f)
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _tiering_ledger_save(d):
    tmp = TIERING_PAUSE_STATE_PATH + '.tmp'
    with open(tmp, 'w') as f:
        _json.dump(d, f)
    os.replace(tmp, TIERING_PAUSE_STATE_PATH)


def _tiering_resume_stale(now=None):
    """Resume ledger entries older than TIERING_PAUSE_MAX_MIN. Never raises."""
    now = time.time() if now is None else now
    with _tiering_ledger_lock:
        led = _tiering_ledger_load()
        stale = [h for h, ts in led.items() if not isinstance(ts, (int, float)) or now - ts > TIERING_PAUSE_MAX_MIN * 60]
        for h in stale:
            try:
                deluge_resume_torrent(h)
                led.pop(h, None)
                log.warning(f'[tiering] auto-resumed stale paused torrent {h[:8]}')
            except Exception as e:
                log.warning(f'[tiering] stale resume of {h[:8]} failed: {e}')
        if stale:
            try:
                _tiering_ledger_save(led)
            except Exception as e:
                log.warning(f'[tiering] ledger save failed: {e}')


def _tiering_paths_from_request():
    """(paths, error_response). Body: newline-separated paths or {"paths": [...]}."""
    body = (request.get_data(as_text=True) or '').strip()
    if body.startswith('{'):
        try:
            paths = _json.loads(body).get('paths', [])
        except Exception as e:
            return None, (jsonify({'ok': False, 'error': f'JSON parse: {e}'}), 400)
    else:
        paths = [ln for ln in body.split('\n') if ln.strip()]
    paths = [p for p in paths if isinstance(p, str) and p.startswith('/')]
    if not paths:
        return None, (jsonify({'ok': False, 'error': 'no absolute paths in body'}), 400)
    return paths, None


def _tiering_torrents():
    """(torrents, error_response) after resuming stale ledger pauses."""
    try:
        deluge_login()
        _tiering_resume_stale()
        torrents = _deluge_rpc('core.get_torrents_status', [{}, tiering_gate.FIELDS])
    except Exception as e:
        return None, (jsonify({'ok': False, 'error': f'deluge unavailable: {e}'}), 503)
    if not isinstance(torrents, dict):
        return None, (jsonify({'ok': False, 'error': 'deluge returned no torrent list'}), 503)
    return torrents, None


def _tiering_keep_seeding():
    return request.args.get('keep_seeding') == '1'


def _tiering_alert_type_only(reason):
    """'FileNotFoundError: [Errno 2] /x' -> 'FileNotFoundError'; any other text -> 'error'; empty -> ''."""
    if not reason:
        return ''
    head = reason.split(':', 1)[0].strip()
    ok = (0 < len(head) <= 64 and head.replace('_', '').replace('.', '').isalnum() and not head[0].isdigit()
          and head.endswith(('Error', 'Exception', 'Exit', 'Timeout', 'Warning')))
    return head if ok else 'error'


@app.route('/tiering/alert', methods=['POST'])
def tiering_alert_route():
    """Where the tiering runner's alerts (promote_failed, restub_unreadable, ...) land. The runner already
    needs TIERING_API, so this works in production with no new secret. Body: {kind, id, detail, message}.
    Writes one activity line (category tiering-alert, shown at /digest) and sends a Pushover push when
    PUSHOVER_TOKEN and PUSHOVER_USER are set (a no-op otherwise). Answers 400 on a body without a kind."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not str(body.get('kind') or '').strip():
        return jsonify({'ok': False, 'error': 'body needs a kind'}), 400
    kind = str(body['kind'])[:64]
    ident = str(body.get('id', ''))[:64]
    detail = body.get('detail') if isinstance(body.get('detail'), dict) else {}
    why = str(detail.get('reason') or detail.get('why') or '')[:200]
    summary = f'{kind} id={ident}' + (f' ({why})' if why else '')
    ny = body.get('needs_you')
    if not (isinstance(ny, dict) and ny.get('close')):  # a solved item gets no digest line
        record_activity('tiering-alert', summary)
    if isinstance(ny, dict):  # the only alerts that push: a person is needed (needs_you_scheduler sends it)
        needs_you.note(NEEDS_YOU_STATE, body, time.time())
    if kind != 'alert_test':  # every other alert stays on /digest
        return jsonify({'ok': True, 'pushed': False}), 200
    # the operator's test goes to a third party: the failure's type only, never its text (paths, titles)
    push_why = _tiering_alert_type_only(why)
    pushed = push_person(f'plex tiering: {kind}', f'{kind} id={ident}' + (f' ({push_why})' if push_why else ''))
    return jsonify({'ok': True, 'pushed': bool(pushed)}), 200


@app.route('/needs-you', methods=['GET'])
def needs_you_page():
    # Any verified login: this path has its own Cloudflare Access app, and its policy decides who gets in.
    # Checked here because APP_AUTH_MODE may only log.
    _, err = _require_auth()
    if err:
        return err
    # never inside another site's frame: a hidden one could catch the taps
    return needs_you.page(NEEDS_YOU_STATE), 200, {'X-Frame-Options': 'DENY'}


@app.route('/needs-you/decide', methods=['POST'])  # in app_auth.ACTION_ROUTES: JSON only
def needs_you_decide():
    _, err = _require_auth()
    if err:
        return err
    body = request.get_json(silent=True) if request.is_json else None
    if not isinstance(body, dict) or not needs_you.decide(NEEDS_YOU_STATE, body.get('key'), body.get('action'), time.time()):
        return jsonify({'ok': False, 'error': 'no such open item or action'}), 409
    return jsonify({'ok': True}), 200


@app.route('/tiering/needs-you/decisions', methods=['GET'])
def tiering_needs_you_decisions():
    return jsonify({'ok': True, **needs_you.poll(NEEDS_YOU_STATE, time.time())}), 200


@app.route('/tiering/needs-you/result', methods=['POST'])
def tiering_needs_you_result():
    b = request.get_json(silent=True) if request.is_json else None
    if not isinstance(b, dict) or not needs_you.result(NEEDS_YOU_STATE, b.get('key'), b.get('seq'), b.get('ok') is True,
                                                       b.get('text') or '', time.time()):
        return jsonify({'ok': False}), 409
    return jsonify({'ok': True}), 200


def needs_you_scheduler():
    """Every minute: the push for new items, and an item when the tiering runner has gone quiet."""
    while True:
        time.sleep(60)
        try:
            needs_you.tick(NEEDS_YOU_STATE, time.time(), push_person, os.environ.get('NEEDS_YOU_URL', ''))
        except Exception as e:
            log.warning(f'[needs-you] {type(e).__name__}')


@app.route('/tiering/alert-channel', methods=['GET'])
def tiering_alert_channel_route():
    """Whether an alert posted to /tiering/alert can reach a phone (push credentials present) or only the
    digest page. The runner asks at start and logs one line. Never returns a credential."""
    return jsonify({'ok': True, 'push': push_configured()}), 200


@app.route('/tiering/active-roots', methods=['GET'])
def tiering_active_roots_route():
    """Content roots (Deluge namespace) of torrents that are not paused, for the
    glacier mover's evict phase: it moves those roots off the glacier disk so the
    disk can spin down. ?format=tsv returns state<TAB>root lines. Read-only
    (besides resuming stale pauses); Deluge trouble answers 503."""
    torrents, err = _tiering_torrents()
    if err:
        return err
    rows = tiering_gate.active_roots(torrents)
    if request.args.get('format') == 'tsv':
        return app.response_class(''.join(f'{st}\t{root}\n' for st, root in rows), mimetype='text/plain'), 200
    return jsonify({'ok': True, 'roots': [{'state': st, 'root': root} for st, root in rows]}), 200


@app.route('/tiering/torrent-gate', methods=['POST'])
def tiering_torrent_gate_route():
    """Glacier mover gate, classification only (no side effects besides resuming
    stale pauses). Body: newline-separated paths (Deluge namespace) or
    {"paths": [...]}. Each path comes back free / pause / wait (see tiering_gate).
    ?keep_seeding=1 (the fill phase) makes paths of seeding/queued torrents wait.
    ?format=tsv returns status<TAB>reason<TAB>path lines for the bash mover. Any
    Deluge trouble answers 503 so the mover treats every file as 'wait'.
    Torrents are never removed from here."""
    paths, err = _tiering_paths_from_request()
    if err:
        return err
    torrents, err = _tiering_torrents()
    if err:
        return err
    rows = tiering_gate.classify_paths(paths, torrents, keep_seeding=_tiering_keep_seeding())
    if request.args.get('format') == 'tsv':
        return app.response_class(tiering_gate.to_tsv(rows), mimetype='text/plain'), 200
    counts = {}
    for r in rows:
        counts[r['status']] = counts.get(r['status'], 0) + 1
    return jsonify({'ok': True, 'counts': counts, 'paths': rows}), 200


@app.route('/tiering/torrent-pause', methods=['POST'])
def tiering_torrent_pause_route():
    """Pause the torrents owning one unit's files, right before the mover copies it.
    Body as /tiering/torrent-gate (the unit's Deluge-namespace paths, same
    ?keep_seeding). Re-classifies first: any 'wait' path -> 409 and nothing is paused. A torrent someone else
    already paused is left alone (reported as foreign, never resumed by us). Each
    torrent we pause is written to the ledger (TIERING_PAUSE_STATE_PATH) so a
    crashed mover cannot strand it paused: stale entries (TIERING_PAUSE_MAX_MIN)
    are resumed by the next call. If any pause fails, those already paused by
    this call are resumed and the answer is 503. Plain-text answer, one line per
    torrent: `paused<TAB>hash` (ours, resume it) or `foreign<TAB>hash`."""
    paths, err = _tiering_paths_from_request()
    if err:
        return err
    torrents, err = _tiering_torrents()
    if err:
        return err
    rows = tiering_gate.classify_paths(paths, torrents, keep_seeding=_tiering_keep_seeding())
    to_pause, already, blockers = tiering_gate.pause_plan(rows, torrents)
    if blockers:
        return jsonify({'ok': False, 'error': 'not pausable: ' + blockers[0]['reason']}), 409
    done = []
    with _tiering_ledger_lock:
        led = _tiering_ledger_load()
        # ours from an earlier call that is still inside the limit and still paused
        mine = [h for h in already if h in led]
        foreign = [h for h in already if h not in led]
        try:
            for h in to_pause:
                deluge_pause_torrent(h)
                led[h] = time.time()
                done.append(h)
                _tiering_ledger_save(led)
        except Exception as e:
            for h in done:
                try:
                    deluge_resume_torrent(h)
                    led.pop(h, None)
                except Exception as e2:
                    log.warning(f'[tiering] rollback resume of {h[:8]} failed: {e2}')
            try:
                _tiering_ledger_save(led)
            except Exception:
                pass
            return jsonify({'ok': False, 'error': f'pause failed: {e}'}), 503
    lines = ''.join(f'paused\t{h}\n' for h in done + mine) + ''.join(f'foreign\t{h}\n' for h in foreign)
    return app.response_class(lines, mimetype='text/plain'), 200


@app.route('/tiering/torrent-resume', methods=['POST'])
def tiering_torrent_resume_route():
    """Resume torrents the pause endpoint paused. Body: newline-separated hashes
    or {"hashes": [...]}. Only hashes in the ledger are resumed (a torrent the
    gate did not pause is never touched); resumed entries leave the ledger. A
    failed resume keeps its entry and answers 503 (stale auto-resume retries)."""
    body = (request.get_data(as_text=True) or '').strip()
    if body.startswith('{'):
        try:
            hashes = _json.loads(body).get('hashes', [])
        except Exception as e:
            return jsonify({'ok': False, 'error': f'JSON parse: {e}'}), 400
    else:
        hashes = [ln.strip() for ln in body.split('\n') if ln.strip()]
    hashes = [h for h in hashes if isinstance(h, str) and h]
    if not hashes:
        return jsonify({'ok': False, 'error': 'no hashes in body'}), 400
    try:
        deluge_login()
    except Exception as e:
        return jsonify({'ok': False, 'error': f'deluge unavailable: {e}'}), 503
    out, failed = [], False
    with _tiering_ledger_lock:
        led = _tiering_ledger_load()
        for h in hashes:
            if h not in led:
                out.append(f'ignored\t{h}')
                continue
            try:
                deluge_resume_torrent(h)
                led.pop(h, None)
                out.append(f'resumed\t{h}')
            except Exception as e:
                failed = True
                out.append(f'failed\t{h}')
                log.warning(f'[tiering] resume of {h[:8]} failed: {e}')
        try:
            _tiering_ledger_save(led)
        except Exception as e:
            log.warning(f'[tiering] ledger save failed: {e}')
    return app.response_class('\n'.join(out) + '\n', mimetype='text/plain'), (503 if failed else 200)


@app.route('/torrent-breakdown', methods=['GET'])
def torrent_breakdown_route():
    deluge_login()
    torrents = _deluge_rpc('core.get_torrents_status', [{}, torrent_breakdown.FIELDS]) or {}
    return jsonify(torrent_breakdown.breakdown(torrents)), 200


def _plex_for_move_list(path, params, token):
    r = requests.get(f'{PLEX_URL}{path}', params=dict(params or {}), headers={
        'Accept': 'application/json', 'X-Plex-Token': token}, timeout=30)
    r.raise_for_status()
    return r.json()


def _plextv_for_move_list(url, token):
    r = requests.get(url, headers={'X-Plex-Token': token, 'X-Plex-Client-Identifier': 'plex-automation-move-list'},
                     timeout=30)
    r.raise_for_status()
    return r.text


@app.route('/move-list', methods=['GET'])
def move_list_route():
    """What would move to the cloud Plex: auto (next 3 unwatched of recent shows, movies in progress) plus
    every user's 'Move' playlist, de-duplicated by file. Read-only on Plex. ?format=json for dr-state."""
    if not PLEX_TOKEN:
        return jsonify({'ok': False, 'error': 'no PLEX_TOKEN'}), 400
    data = move_list.build(_plex_for_move_list, _plextv_for_move_list, PLEX_TOKEN, time.time())
    if request.args.get('format') == 'json':
        return jsonify(data), 200
    from html import escape
    rows = ''.join('<tr><td>%s</td><td>%s</td><td style="text-align:right">%.2f</td><td>%s</td></tr>' % (
        escape(i['title']), escape(i['type'] or ''), i['size_gb'], escape(', '.join(i['reasons']))) for i in data['items'])
    html = ('<!doctype html><meta charset="utf-8"><title>Move list</title>'
            '<body style="font-family:system-ui;margin:16px"><h1>Move list</h1>'
            '<p>%d items, %.2f GB total (%d users read, %d errors)</p>'
            '<table border="0" cellpadding="4"><tr><th>Title</th><th>Type</th><th>GB</th><th>Why</th></tr>%s</table></body>'
            % (data['count'], data['total_gb'], data['users'], data['errors'], rows))
    return app.response_class(html, mimetype='text/html'), 200


@app.route('/episode-retention', methods=['GET'])
def episode_retention_route():
    # Always a dry-run report, whatever EPISODE_RETENTION_APPLY says.
    env = {k: v for k, v in os.environ.items() if k != 'EPISODE_RETENTION_APPLY'}
    return jsonify(episode_retention_run(env=env)), 200


# ── Duplicate media folder scan ──────────────────────────────────────────────
# When a new torrent lands for content that already has a library folder, the
# import can end up beside the existing folder instead of replacing it,
# leaving `Movie Name (2020)` next to `Movie Name (2020) (1)`. Detection only:
# which copy is the keeper depends on what the arrs think they're tracking, and
# deleting the wrong one loses the library file, so this reports and stops.

MEDIA_ROOTS = [p.strip() for p in os.environ.get('MEDIA_ROOTS', '/media/movies,/media/tv').split(',') if p.strip()]
# Trailing collision suffixes only. `\(\d{1,3}\)` deliberately stops at 3
# digits so a 4-digit year — `Movie Name (2020)` — is never stripped and two
# different years of the same title don't collapse into one false dupe.
_DUP_SUFFIX_RE = re.compile(r'(?:\s*\(\d{1,3}\)|\s*-\s*copy|_\d{1,2})$', re.IGNORECASE)

def _dup_folder_key(name):
    return re.sub(r'[^a-z0-9]+', '', _DUP_SUFFIX_RE.sub('', name.strip()).lower())

def find_duplicate_media_folders():
    """Sibling folders under the media roots whose names differ only by a
    collision suffix. Sizes are computed only for actual hits — the scan
    itself is scandir-only, which is what makes it cheap enough to ride the
    6-hourly scheduler."""
    parents = []
    for root in MEDIA_ROOTS:
        if not os.path.isdir(root):
            log.debug(f'dupe-folder scan: {root} not mounted, skipping')
            continue
        parents.append(root)
        # One level down too, so `Series/Season 01 (1)` is caught as well.
        try:
            parents.extend(e.path for e in os.scandir(root) if e.is_dir())
        except OSError as e:
            log.warning(f'dupe-folder scan: {root}: {e}')
    findings = []
    for parent in parents:
        groups = {}
        try:
            for e in os.scandir(parent):
                if e.is_dir():
                    groups.setdefault(_dup_folder_key(e.name), []).append(e.path)
        except OSError:
            continue
        for key, paths in groups.items():
            if len(paths) > 1 and key:
                findings.append({
                    'key': key,
                    'parent': parent,
                    'folders': [
                        {'path': p, 'size_gb': round(_du(p) / (1024 ** 3), 2)}
                        for p in sorted(paths)
                    ],
                })
    return findings

# Report each finding to the digest once per process, so a dupe that the user
# has decided to leave alone doesn't re-post every 6 hours forever.
_reported_dupe_folders = set()

def _duplicate_folder_llm_max():
    try:
        return max(0, int(os.environ.get('DUPLICATE_FOLDER_LLM_MAX') or 10))
    except ValueError:
        return 10


def _dup_suffix_class(name):
    s = name.strip()
    m = _DUP_SUFFIX_RE.search(s)
    if not m:
        return 'none'
    t = m.group(0).strip().lower()
    return 'copy' if 'copy' in t else 'underscore_number' if t.startswith('_') else 'paren_number'


def _duplicate_folder_facts(finding):
    """duplicate_folder facts: counts, sizes and suffix classes only, no folder names or paths."""
    parent = finding.get('parent') or ''
    root = next((r for r in MEDIA_ROOTS if parent == r or parent.startswith(r.rstrip('/') + '/')), '')
    folders = finding.get('folders') or []
    sizes = sorted((float(f.get('size_gb') or 0) for f in folders), reverse=True)
    return {'media': 'tv' if 'tv' in os.path.basename(root.rstrip('/')).lower() else 'movies' if root else 'unknown',
            'level': 'library_root' if parent == root else 'nested', 'folder_count': len(folders),
            'suffixes': sorted(_dup_suffix_class(os.path.basename(f.get('path') or '')) for f in folders),
            'sizes_gb': sizes, 'empty_folders': sum(1 for s in sizes if s <= 0), 'rules_action': 'ask'}


def _duplicate_folder_shadow(findings):
    """Ask the model about each new finding; log only. Runs off-thread after the digest lines are written."""
    if not findings or _llm_mode('duplicate_folder') == 'off':
        return
    cap, asked = _duplicate_folder_llm_max(), 0
    for f in findings:
        if asked >= cap:
            break
        qinfo = {}
        try:
            _llm_advise('duplicate_folder', _duplicate_folder_facts(f), 'ask', qinfo)
        except Exception as e:  # noqa: BLE001
            log.warning(f'[llm] duplicate_folder failed: {e}')
            continue
        if qinfo.get('layer') != 'cache':
            asked += 1


def duplicate_folder_scan():
    try:
        findings = find_duplicate_media_folders()
    except Exception as e:
        log.error(f'Duplicate folder scan failed: {e}')
        return
    new = [f for f in findings if f['key'] not in _reported_dupe_folders]
    for f in new:
        _reported_dupe_folders.add(f['key'])
        detail = ', '.join(f'{os.path.basename(x["path"])} ({x["size_gb"]}GB)' for x in f['folders'])
        record_activity('dupe-folder', f'Duplicate folders in {f["parent"]}: {detail}')
    log.info(f'Duplicate folder scan: {len(findings)} group(s), {len(new)} new')
    if new and _llm_mode('duplicate_folder') != 'off':
        _run_llm_shadow('duplicate_folder', functools.partial(_duplicate_folder_shadow, new))

@app.route('/duplicate-folders', methods=['GET'])
def duplicate_folders():
    findings = find_duplicate_media_folders()
    return jsonify({
        'ok': True,
        'roots': MEDIA_ROOTS,
        'count': len(findings),
        'findings': findings,
        'note': 'detection only — nothing is deleted automatically',
    }), 200


# ── Unregistered (dead) torrent sweep ────────────────────────────────────────
# Torrents whose tracker says it dropped them (UNREGISTERED_MARKERS, the one list
# of phrases) can never seed or download again. Default is a DRY RUN: the findings
# show on /digest and nothing changes. With UNREGISTERED_APPLY=1:
#   - still in a Sonarr/Radarr queue (not imported): drop the queue item with
#     blocklist so the arr searches again; removeFromClient=False, the Deluge side
#     always goes through remove_torrent below;
#   - then remove_torrent(), so its guards (SEED_DAYS floor, library-seed guard)
#     still apply; a refusal is listed on /digest;
#   - already imported: remove_torrent() only, the library copy stays.
# Healthy torrents and other tracker errors (timeouts, unreachable, DNS) are left alone.
UNREGISTERED_APPLY = os.environ.get('UNREGISTERED_APPLY', '').lower() in ('1', 'true', 'yes')
UNREGISTERED_SWEEP_INTERVAL = 3600   # at most once an hour
_unregistered_last = [0.0]
_unregistered_report = {'ts': None, 'apply': False, 'rows': []}   # newest sweep, shown on /digest
_unregistered_reported = set()   # (hash, outcome) already written to the activity log, so a refusal is not repeated hourly
SWEEP_TORRENT_FIELDS = ['name', 'label', 'save_path', 'seeding_time', 'is_finished', 'progress', 'state',
                        'total_uploaded', 'tracker_status', 'time_added', 'tracker_host']
# Blast-radius limits for apply. When most of one tracker's torrents say "unregistered" at once, that is a
# tracker or account problem, not dead torrents: list them and change nothing. And at most
# UNREGISTERED_MAX_PER_PASS removals per hourly pass; the rest wait for the next pass.
UNREGISTERED_MASS_MIN = 5
UNREGISTERED_MASS_SHARE = 0.8
UNREGISTERED_MAX_PER_PASS = 25
# Model triage (kind unregistered_triage, free layers only): per dead torrent the model picks keep / remove_keep_library
# / remove_and_research / ask. LLM_MODE_UNREGISTERED_TRIAGE (else LLM_DECISIONS) off = never asked. It is only LOGGED:
# the rules above decide, at most UNREGISTERED_LLM_MAX new questions per sweep (cached answers last 24 h), and the
# blast-radius guard above is never put to the model.
UNREGISTERED_LLM_MAX_DEFAULT = 10


def _unregistered_llm_max():
    try:
        return max(0, int(os.environ.get('UNREGISTERED_LLM_MAX') or UNREGISTERED_LLM_MAX_DEFAULT))
    except ValueError:
        return UNREGISTERED_LLM_MAX_DEFAULT


def _tracker_message_class(status):
    s = (status or '').lower()
    return 'deleted' if 'deleted' in s else 'not_found' if 'not found' in s or 'does not exist' in s \
        else 'unregistered' if 'regist' in s else 'other'


def _unregistered_facts(h, info, row, host, per_host, dead_per_host, now, rules_action):
    """unregistered_triage facts: counts and classes only, no names, paths or hashes."""
    seeded = info.get('seeding_time')
    imported = _arr_imported(h)
    return {'tracker_message_class': _tracker_message_class(info.get('tracker_status')),
            'tracker_unregistered': dead_per_host[host], 'tracker_total': per_host[host],
            'seed_days': int(seeded // 86400) if isinstance(seeded, (int, float)) else None,
            'seed_floor_days': SEED_DAYS,
            'library_copy': 'yes' if imported is True else 'no' if imported is False else 'unknown',
            'library_hardlinked': None,   # not checked here (needs a file listing); unknown
            'age_days': int(row['age_days']) if row['age_days'] is not None else None,
            'label': (info.get('label') or '')[:20], 'in_arr_queue': row['in_queue'],
            'rules_action': rules_action}


def _unregistered_triage(asks):
    """Shadow-only: ask the model about each dead torrent (after the sweep, so it never delays the rules) and log.
    TODO: enforce wiring is out of scope; in enforce mode the answer is still only logged."""
    if not asks or _llm_mode('unregistered_triage') == 'off':
        return
    cap, asked = _unregistered_llm_max(), 0
    for make_facts, rules_action in asks:
        if asked >= cap:
            break
        info = {}
        try:
            facts = make_facts()   # built lazily: the library lookup is a network call
            _llm_advise('unregistered_triage', facts, rules_action, info=info)
        except Exception as e:  # noqa: BLE001
            log.warning(f'[llm] unregistered_triage failed: {e}')
            continue
        if info.get('layer') != 'cache':
            asked += 1


def _arr_queue_by_hash():
    """({hash: {'who', 'ids'}}, {who that could not be read}) from the Sonarr and Radarr queues."""
    out, failed = {}, set()
    for who, url, key, size in (('Sonarr', SONARR_URL, SONARR_API_KEY, 1000), ('Radarr', RADARR_URL, RADARR_API_KEY, 500)):
        if not key:
            continue
        try:
            r = requests.get(f'{url}/api/v3/queue', headers={'X-Api-Key': key},
                             params={'pageSize': size}, timeout=15)
            r.raise_for_status()
            for item in r.json().get('records') or []:
                h = (item.get('downloadId') or '').lower()
                if h and item.get('id') is not None:
                    out.setdefault(h, {'who': who, 'ids': []})['ids'].append(item['id'])
        except Exception as e:
            log.warning(f'[unregistered] {who} queue read failed ({type(e).__name__}); its torrents are left alone')
            failed.add(who)
    return out, failed


def _arr_blocklist_queue_items(who, ids):
    """Drop queue items with blocklist so the arr searches again; never touches the client."""
    base, key = (SONARR_URL, SONARR_API_KEY) if who == 'Sonarr' else (RADARR_URL, RADARR_API_KEY)
    params = {'removeFromClient': False, 'blocklist': True}
    if who == 'Sonarr':
        r = requests.delete(f'{base}/api/v3/queue/bulk', headers={'X-Api-Key': key}, params=params,
                            json={'ids': list(ids)}, timeout=15)
        r.raise_for_status()
    else:
        for qid in ids:
            r = requests.delete(f'{base}/api/v3/queue/{qid}', headers={'X-Api-Key': key}, params=params, timeout=15)
            r.raise_for_status()


def _label_owner(label):
    lab = (label or '').lower()
    return 'Sonarr' if lab.startswith('sonarr') else 'Radarr' if lab.startswith('radarr') else None


def unregistered_sweep(apply=None, now=None):
    """One pass. Returns the report rows (also kept for /digest). apply=None follows UNREGISTERED_APPLY."""
    apply = UNREGISTERED_APPLY if apply is None else apply
    now = time.time() if now is None else now
    deluge_login()
    torrents = get_all_torrents(SWEEP_TORRENT_FIELDS, force=True)
    dead = {h: i for h, i in torrents.items() if torrent_is_unregistered(i)}
    rows = []
    host_of = lambda i: (i.get('tracker_host') or '').lower()   # noqa: E731
    per_host = collections.Counter(host_of(i) for i in torrents.values())
    dead_per_host = collections.Counter(host_of(i) for i in dead.values())
    mass = {host for host, n in dead_per_host.items()
            if n >= UNREGISTERED_MASS_MIN and n / per_host[host] >= UNREGISTERED_MASS_SHARE}
    for host in mass:
        if (host, 'mass') not in _unregistered_reported:
            _unregistered_reported.add((host, 'mass'))
            log.warning(f'[unregistered] {dead_per_host[host]} of {per_host[host]} torrents on {host or "?"} say unregistered; left alone')
            record_activity('unregistered', f'{dead_per_host[host]} of {per_host[host]} torrents on {host or "one tracker"} '
                            'say unregistered at once: looks like a tracker or account problem, nothing removed')
    applied = 0
    asks = []
    if dead:
        queue, failed = _arr_queue_by_hash()
        for h, info in sorted(dead.items(), key=lambda kv: kv[1].get('time_added') or 0):
            q = queue.get(h.lower())
            owner = q['who'] if q else _label_owner(info.get('label'))
            added = info.get('time_added')
            row = {'hash': h, 'name': info.get('name') or h, 'state': info.get('state'),
                   'age_days': round((now - added) / 86400, 1) if isinstance(added, (int, float)) else None,
                   'arr': owner, 'in_queue': bool(q), 'tracker_status': info.get('tracker_status')}
            skip = None
            if host_of(info) in mass:
                skip = row['would'] = (f'skip: {dead_per_host[host_of(info)]} of {per_host[host_of(info)]} torrents on this '
                                       'tracker say it (tracker or account problem)')
            elif q:
                row['would'] = f'blocklist {owner} queue item(s), then remove torrent'
            elif owner in failed:
                skip = row['would'] = f'skip: {owner} queue unreadable'
            else:
                row['would'] = 'remove torrent only (library copy stays)'
            row['outcome'] = 'dry-run'
            if apply:
                if skip:
                    row['outcome'] = skip
                elif applied >= UNREGISTERED_MAX_PER_PASS:
                    row['outcome'] = f'waiting: {UNREGISTERED_MAX_PER_PASS} per pass, next pass takes it'
                else:
                    applied += 1
                    row['outcome'] = _unregistered_apply_one(h, info, q, owner)
            rows.append(row)
            if host_of(info) not in mass:   # the mass-outage guard stays a rule: never put to the model
                seeded = info.get('seeding_time') or 0
                keep_rule = bool(skip) or seeded < SEED_DAYS * 86400 or \
                    str(row['outcome']).startswith(('refused', 'waiting', 'error'))
                asks.append(((h, info, row, host_of(info)), 'keep' if keep_rule else 'remove'))
    _unregistered_report.update(ts=datetime.now().isoformat(timespec='seconds'), apply=bool(apply), rows=rows)
    log.info(f'[unregistered] sweep: {len(rows)} dead torrent(s), {"apply" if apply else "dry run"}')
    try:
        if asks and _llm_mode('unregistered_triage') != 'off':
            _run_llm_shadow('unregistered_triage', functools.partial(_unregistered_triage, [
                (functools.partial(_unregistered_facts, *a, per_host, dead_per_host, now, r), r) for a, r in asks]))
    except Exception as e:  # noqa: BLE001
        log.warning(f'[llm] unregistered_triage skipped: {e}')
    return rows


def _unregistered_apply_one(h, info, q, owner):
    name = info.get('name') or h
    try:
        if q:
            _arr_blocklist_queue_items(owner, q['ids'])
            log.info(f'[unregistered] {owner}: blocklisted queue item(s) {q["ids"]} for "{name}"')
            record_activity('unregistered', f'Blocklisted "{name}" in the {owner} queue (tracker dropped it); {owner} will search again')
        # Same guards as every other removal: SEED_DAYS floor, library-seed guard. Imported or unknown
        # ownership keeps the files unless an import is confirmed; a queue item's download is dead, so its files go.
        keep = not q and _arr_imported(h) is not True
        r = remove_torrent(h, remove_data=not keep, info=info)
    except Exception as e:
        log.error(f'[unregistered] {name}: {type(e).__name__}: {e}')
        return f'error: {type(e).__name__}'
    if r == DEFERRED:
        if (h, 'refused') not in _unregistered_reported:
            _unregistered_reported.add((h, 'refused'))
            record_activity('unregistered', f'Kept dead torrent "{name}": the {SEED_DAYS}-day seed floor refused the removal')
        return f'refused by seed floor ({SEED_DAYS}d)'
    log.info(f'[unregistered] removed "{name}"' + (' (files kept)' if keep else ''))
    record_activity('unregistered', f'Removed dead torrent "{name}" (tracker dropped it)' + (' - files kept' if keep else ''))
    _unregistered_reported.discard((h, 'refused'))
    return 'removed (files kept)' if keep else 'removed'


def unregistered_sweep_tick(now=None):
    """Runs on the maintenance tick but at most once per UNREGISTERED_SWEEP_INTERVAL."""
    now = time.time() if now is None else now
    if now - _unregistered_last[0] < UNREGISTERED_SWEEP_INTERVAL:
        return None
    _unregistered_last[0] = now
    return unregistered_sweep(now=now)


def _digest_llm_html():
    lines = _llm_below_target_lines()
    if not lines:
        return ''
    return '<h2>LLM advisor below target (7 days)</h2><ul>' + ''.join(
        '<li>' + ln.replace('&', '&amp;').replace('<', '&lt;') + '</li>' for ln in lines) + '</ul>'


def _digest_abandoned_html():
    rep = abandoned_audit_load()
    h = lambda v: _html_escape(str('' if v is None else v))   # noqa: E731
    if not rep:
        return '<h2>Abandoned files</h2><div class="sub">no audit yet</div>'
    gb = lambda n: f'{(n or 0) / 1e9:.1f} GB'   # noqa: E731
    when = datetime.fromtimestamp(rep.get('finished_at') or 0, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    src = ' · '.join(f'{h(k)} {h(v)}' for k, v in (rep.get('sources') or {}).items())
    out = [f'<h2>Abandoned files (report only)</h2><div class="sub">last run {h(when)} · {src} · '
           f'<a href="/abandoned-audit">json</a></div>']
    for name, b in (rep.get('buckets') or {}).items():
        out.append(f"<h3>{h(name)}: {h(b.get('count'))} · {gb(b.get('bytes'))} · "
                   f"{gb(b.get('reclaim_bytes'))} reclaimable</h3>")
        if b.get('status') == 'incomplete':
            out.append(f"<div class='sub'>incomplete: {h(b.get('note') or 'a source failed')}</div>")
            continue
        rows = (b.get('rows') or [])[:20]
        if rows:
            out.append('<table>' + ''.join(
                f"<tr><td>{h(r.get('path'))}</td><td>{gb(r.get('size'))}</td><td>{h(r.get('reason'))}</td></tr>"
                for r in rows) + '</table>')
    return ''.join(out)


def _digest_unregistered_html():
    rep = _unregistered_report
    if not rep['ts']:
        return ''
    head = ('applied' if rep['apply'] else 'dry run, nothing changed') + f" - {rep['ts']}"
    esc = lambda v: str('' if v is None else v).replace('&', '&amp;').replace('<', '&lt;')   # noqa: E731
    body = ''.join(
        f"<tr><td>{esc(r['name'])}</td><td>{esc(r['age_days'])}d</td><td>{esc(r['state'])}</td>"
        f"<td>{esc(r['arr'] or '-')}</td><td>{esc(r['outcome'] if rep['apply'] else r['would'])}</td></tr>"
        for r in rep['rows'])
    return (f"<h2>Dead torrents (tracker dropped them): {len(rep['rows'])}</h2><div class='sub'>{head}</div>"
            f"<table><tr><td><b>name</b></td><td><b>age</b></td><td><b>state</b></td><td><b>arr</b></td>"
            f"<td><b>{'result' if rep['apply'] else 'apply would'}</b></td></tr>"
            f"{body or '<tr><td>none</td></tr>'}</table>")


# ── Sonarr/Radarr health (arr_health.py): outage and removed-from-TVDB pushes every tick, broken library
# files every ARR_BROKEN_INTERVAL. Broken files are report-only unless ARR_HEALTH_APPLY=1.
ARR_HEALTH_APPLY = os.environ.get('ARR_HEALTH_APPLY', '').lower() in ('1', 'true', 'yes')
ARR_HEALTH_STATE = os.environ.get('ARR_HEALTH_STATE', '/data/arr_health_state.json')
ARR_HEALTH_INTERVAL = int(os.environ.get('ARR_HEALTH_INTERVAL', '300'))
ARR_BROKEN_INTERVAL = int(os.environ.get('ARR_BROKEN_INTERVAL', '21600'))
_arr_health_lock = threading.Lock()


class ArrHealthIO:
    """The I/O arr_health needs, over this app's Sonarr/Radarr/Deluge settings."""

    def __init__(self):
        self._arrs = {who: (url, key) for who, url, key in
                      (('Sonarr', SONARR_URL, SONARR_API_KEY), ('Radarr', RADARR_URL, RADARR_API_KEY)) if key}
        self.services = list(self._arrs)
        self.advice = []

    def _req(self, method, who, path, **kw):
        url, key = self._arrs[who]
        r = requests.request(method, f'{url}{path}', headers={'X-Api-Key': key}, timeout=60, **kw)
        r.raise_for_status()
        return r.json() if r.content else None

    def get(self, who, path, params=None):
        return self._req('GET', who, path, params=params)

    def post(self, who, path, body):
        return self._req('POST', who, path, json=body)

    def delete(self, who, path):
        return self._req('DELETE', who, path)

    def deluge_ok(self):
        ok = _deluge_rpc('web.connected', [])
        if ok is None:   # session expired: log in once and ask again
            deluge_login()
            ok = _deluge_rpc('web.connected', [])
        return bool(ok)

    def deluge_has(self, h):
        return bool(_deluge_rpc('core.get_torrent_status', [h, ['name']]))

    def deluge_recheck(self, h):
        deluge_force_recheck(h)

    def push(self, title, message):
        send_pushover(title, message)

    def advise(self, facts):
        """arr_health (shadow only): remember the facts of a push that is going out; the tick queues them after."""
        self.advice.append(facts)

    def record(self, category, summary):
        record_activity(category, summary)

    def busy(self, path):
        return stream_busy([path])

    def is_offloaded(self, path):
        """True when the library file is a symlink: the tiering offload swaps an offloaded item's file for a
        symlink into tierfs, and nothing else puts a symlink there. arr_health leaves those to tiering.
        None means unknown (path not under /data, library root not mounted, or a stat error other than
        'missing', or the file is missing and so is its folder: a vanished folder is a mount problem, not a
        file that was never there); arr_health keeps unknown apart and deletes nothing on it."""
        local = _relink_path(path)
        if not local or not os.path.isdir(RELINK_DATA_ROOT):
            return None
        try:
            return stat.S_ISLNK(os.lstat(local).st_mode)
        except FileNotFoundError:
            return False if os.path.isdir(os.path.dirname(local)) else None
        except OSError:
            return None

    def file_mtime(self, path):
        local = _relink_path(path)   # arr '/data/X' -> RELINK_DATA_ROOT/X inside this container
        if not local:
            return None
        try:
            return os.stat(local).st_mtime
        except OSError:
            return None

    def log(self, msg):
        log.warning(msg)


def _arr_health_load():
    try:
        with open(ARR_HEALTH_STATE) as f:
            return _json.load(f)
    except (OSError, ValueError):
        return {}


def _arr_health_llm_max():
    try:
        return max(0, int(os.environ.get('ARR_HEALTH_LLM_MAX') or 10))
    except ValueError:
        return 10


def _arr_health_shadow(facts_rows):
    """arr_health (SHADOW ONLY, free layers only): ask the model about each push that went out and log the answer
    next to the rules' action (notify). Facts are event, service, check name and minutes only. Runs off-thread."""
    if not facts_rows or _llm_mode('arr_health') == 'off':
        return
    cap, asked = _arr_health_llm_max(), 0
    for facts in facts_rows:
        if asked >= cap:
            break
        qinfo = {}
        try:
            _llm_advise('arr_health', facts, 'notify', qinfo)
        except Exception as e:  # noqa: BLE001
            log.warning(f'[llm] arr_health failed: {e}')
            continue
        if qinfo.get('layer') != 'cache':
            asked += 1


def arr_health_tick(now=None, io=None):
    now = time.time() if now is None else now
    io = io or ArrHealthIO()
    with _arr_health_lock:
        state = _arr_health_load()
        health = arr_health.outage_tick(io, state, now)
        for who, items in health.items():
            arr_health.removed_tick(io, state, who, items)
        if now - state.get('broken_last', 0) >= ARR_BROKEN_INTERVAL:
            state['broken_last'] = now
            rows = arr_health.broken_files_pass(io, state, now, apply=ARR_HEALTH_APPLY)
            log.info(f'[arr-health] broken-file pass: {len(rows)} file(s), {"apply" if ARR_HEALTH_APPLY else "dry run"}')
            stuck = arr_health.stuck_pending_pass(io, state, now, apply=ARR_HEALTH_APPLY)
            log.info(f'[arr-health] stuck-import pass: {len(stuck)} item(s), {"apply" if ARR_HEALTH_APPLY else "dry run"}')
        _write_json_atomic(ARR_HEALTH_STATE, state)
    rows = getattr(io, 'advice', None)
    if rows and _llm_mode('arr_health') != 'off':
        _run_llm_shadow('arr_health', functools.partial(_arr_health_shadow, list(rows)))
    return state


def arr_health_scheduler():
    while True:
        try:
            arr_health_tick()
        except Exception as e:
            log.error(f'[arr-health] tick failed: {type(e).__name__}: {e}')
        time.sleep(ARR_HEALTH_INTERVAL)


def _digest_arr_health_html():
    fmt = lambda t: datetime.fromtimestamp(t).isoformat(timespec='minutes') if t else ''  # noqa: E731
    try:
        return arr_health.digest_html(_arr_health_load(), fmt)
    except Exception as e:  # noqa: BLE001
        log.debug(f'[arr-health] digest render failed: {e}')
        return ''


# ── Glacier disk (disk1): hold work that would wake it ──────────────────────
# See glacier_hold.py. The switch defaults off. The index and the spin logger's directory are read
# as plain files; nothing here ever touches /mnt/disk1 or /mnt/user.
HOLD_DISK1_UPGRADES = os.environ.get('HOLD_DISK1_UPGRADES', '0').lower() in ('1', 'true', 'yes')
GLACIER_INDEX = os.environ.get('GLACIER_INDEX', '/glacier-spin/glacier-index.txt')
GLACIER_INDEX_MAX_AGE_DAYS = float(os.environ.get('GLACIER_INDEX_MAX_AGE_DAYS', str(glacier_hold.INDEX_MAX_AGE_DAYS)))
GLACIER_SPIN_DIR = os.environ.get('GLACIER_SPIN_DIR', '/glacier-spin')
GLACIER_WINDOW = os.environ.get('GLACIER_WINDOW', glacier_hold.DEFAULT_WINDOW)
GLACIER_TZ = os.environ.get('GLACIER_TZ', '')           # IANA zone for the window; empty = container local time
_gpm = os.environ.get('GLACIER_PATH_MAP', '/data:data').split(':', 1)
GLACIER_PATH_MAP = (_gpm[0], _gpm[1] if len(_gpm) > 1 else '')   # arr container prefix : share prefix
GLACIER_POLL_S = float(os.environ.get('GLACIER_POLL_S', '15'))
GLACIER_STATE = os.environ.get('GLACIER_STATE', '/data/glacier_hold_state.json')
GLACIER_HOLD_LABEL = glacier_hold.HOLD_LABEL
GLACIER_HOLD_ROOT = os.environ.get('GLACIER_HOLD_ROOT', glacier_hold.DEFAULT_HOLD_ROOT)   # share-relative; outside the arr roots
GLACIER_GRAB_TRIES = int(os.environ.get('GLACIER_GRAB_TRIES', '10'))
GLACIER_GRAB_DELAY_S = float(os.environ.get('GLACIER_GRAB_DELAY_S', '3'))
_glacier_tls = threading.local()
_glacier_lock = threading.RLock()
_glacier_checked = set()


def _glacier_load():
    try:
        with open(GLACIER_STATE) as f:
            d = _json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _glacier_held_hashes():
    """Hashes currently held, for the passes that would otherwise relabel or purge them."""
    try:
        return set((_glacier_load().get('held') or {}))
    except Exception:  # noqa: BLE001
        return set()


def _glacier_label_guard(h, label):
    """True when `h` is held for disk1 and someone else (grab throttle, label fixers) wants another label on
    it: the change is not applied, it is recorded as the label to restore on release."""
    if getattr(_glacier_tls, 'bypass', False) or label == GLACIER_HOLD_LABEL:
        return False
    try:
        with _glacier_lock:
            doc = _glacier_load()
            entry = (doc.get('held') or {}).get(h)
            if not entry:
                return False
            entry['label'] = label
            _write_json_atomic(GLACIER_STATE, doc)
        return True
    except Exception:  # noqa: BLE001
        return False


GLACIER_TZ_FILE = os.environ.get('GLACIER_TZ_FILE', '/glacier-localtime')   # the host's /etc/localtime, read-only


def _glacier_now_dt():
    """Now in the host's zone: the nightly window is the mover's, which runs on host local time, and this
    container runs on UTC. GLACIER_TZ (an IANA name) wins; else the host's zone file mounted at
    GLACIER_TZ_FILE; else container local time."""
    from zoneinfo import ZoneInfo
    if GLACIER_TZ:
        try:
            return datetime.now(ZoneInfo(GLACIER_TZ))
        except Exception:  # noqa: BLE001
            pass
    try:
        with open(GLACIER_TZ_FILE, 'rb') as fh:
            return datetime.now(ZoneInfo.from_file(fh))
    except Exception:  # noqa: BLE001
        pass
    return datetime.now()


class GlacierIO:
    """The I/O glacier_hold needs, over this app's Sonarr/Radarr/Deluge settings."""

    def __init__(self, state_doc):
        self.doc = state_doc
        self._arrs = {who: (url, key) for who, url, key in
                      (('Sonarr', SONARR_URL, SONARR_API_KEY), ('Radarr', RADARR_URL, RADARR_API_KEY)) if key}

    def services(self):
        return list(self._arrs)

    def now(self):
        return time.time()

    def _get(self, who, path, params=None):
        url, key = self._arrs[who]
        r = requests.get(f'{url}{path}', headers={'X-Api-Key': key}, params=params, timeout=20)
        r.raise_for_status()
        return r.json()

    def torrents(self):
        deluge_login()
        return get_all_torrents(force=True)

    def queue(self, who):
        size = 1000 if who == 'Sonarr' else 500
        return (self._get(who, '/api/v3/queue', {'pageSize': size}) or {}).get('records') or []

    def old_paths(self, who, recs):
        """Paths of the files these queue rows would replace (empty = not an upgrade)."""
        out = []
        if who == 'Sonarr':
            for ep_id in sorted({r.get('episodeId') for r in recs if r.get('episodeId') is not None}):
                ep = self._get(who, f'/api/v3/episode/{ep_id}') or {}
                if not ep.get('hasFile'):
                    continue
                path = (ep.get('episodeFile') or {}).get('path')
                if not path and ep.get('episodeFileId'):
                    path = (self._get(who, f'/api/v3/episodefile/{ep["episodeFileId"]}') or {}).get('path')
                if path:
                    out.append(path)
        else:
            for mid in sorted({r.get('movieId') for r in recs if r.get('movieId') is not None}):
                mv = self._get(who, f'/api/v3/movie/{mid}') or {}
                if mv.get('hasFile') and (mv.get('movieFile') or {}).get('path'):
                    out.append(mv['movieFile']['path'])
        return out

    def has_grab(self, who, download_id):
        recs = self._get(who, '/api/v3/history', {'downloadId': download_id, 'pageSize': 50}) or {}
        recs = recs.get('records') if isinstance(recs, dict) else recs
        return any(str(r.get('eventType') or '').lower() == 'grabbed'
                   and str(r.get('downloadId') or '').lower() == download_id for r in (recs or []))

    def set_label(self, h, label):
        _glacier_tls.bypass = True
        try:
            set_torrent_label(h, label)
        finally:
            _glacier_tls.bypass = False
        _invalidate_snapshot()

    def refresh(self, who):
        url, key = self._arrs[who]
        requests.post(f'{url}/api/v3/command', headers={'X-Api-Key': key},
                      json={'name': 'RefreshMonitoredDownloads'}, timeout=20).raise_for_status()

    # -- the stopgap link: the better copy hardlinked next to the old one under a marked name ------------
    def pick_source(self, output_path):
        """The download's biggest video file as a '/data/...' path, or None. Walks only the download folder."""
        real = _relink_path(output_path or '')
        if not real or not os.path.exists(real):
            return None
        if os.path.isfile(real):
            return output_path
        best, best_size = None, -1
        for root, _dirs, files in os.walk(real):
            for fn in files:
                if os.path.splitext(fn)[1].lower() not in glacier_hold.VIDEO_EXTS:
                    continue
                try:
                    size = os.stat(os.path.join(root, fn)).st_size
                except OSError:
                    continue
                if size > best_size:
                    best, best_size = posixpath.join(output_path, os.path.relpath(os.path.join(root, fn), real)), size
        return best

    def link(self, src, dst):
        """Hardlink src to dst (both '/data/...' paths, mapped under RELINK_DATA_ROOT). A hardlink shares the
        source's inode, so it can only sit on the source's filesystem; never overwrites."""
        a, b = _relink_path(src), _relink_path(dst)
        if not a or not b:
            raise OSError('unmappable path')
        os.makedirs(os.path.dirname(b), exist_ok=True)
        os.link(a, b)

    def rmdir_empty(self, folder, stop):
        """Remove `folder` and then its parents while empty, never `stop` itself or anything outside it."""
        cur, top = _relink_path(folder), _relink_path(stop)
        if not cur or not top or not cur.startswith(top + os.sep):
            return
        while cur != top:
            try:
                os.rmdir(cur)
            except OSError:
                break
            cur = os.path.dirname(cur)

    def unlink(self, dst):
        b = _relink_path(dst)
        if not b or glacier_hold.LINK_MARK not in os.path.basename(b):
            raise OSError('refusing to remove an unmarked path')
        os.unlink(b)

    def plex_scan(self, folder):
        """Partial scan of one folder: GET /library/sections/{id}/refresh?path=..."""
        local = folder
        plex_path = local
        for plex_prefix, local_prefix in PLEX_PATH_MAP:
            if local == local_prefix or local.startswith(local_prefix.rstrip('/') + '/'):
                plex_path = plex_prefix.rstrip('/') + local[len(local_prefix.rstrip('/')):]
                break
        secs = (_plex_get('/library/sections') or {}).get('MediaContainer', {}).get('Directory') or []
        for sec in secs:
            for loc in sec.get('Location') or []:
                root = (loc.get('path') or '').rstrip('/')
                if root and (plex_path == root or plex_path.startswith(root + '/')):
                    _plex_get(f"/library/sections/{sec['key']}/refresh", {'path': plex_path})
                    return
        raise RuntimeError('no plex section for folder')

    def save(self, held):
        self.doc['held'] = held
        _write_json_atomic(GLACIER_STATE, self.doc)


def _glacier_ups(now_dt=None):
    """{disk: (up, why)} for every cold disk."""
    nd = now_dt or _glacier_now_dt()
    return {d: glacier_hold.disk1_up(GLACIER_SPIN_DIR, GLACIER_WINDOW, nd, d) for d in glacier_hold.COLD_DISKS}


def glacier_tick(now=None, io=None, now_dt=None, sleep=time.sleep):
    """One pass: release when disk1 is up (or the hold was switched off), else hold new candidates;
    Returns a dict of counts."""
    now = time.time() if now is None else now
    out = {}
    with _glacier_lock:
        doc = _glacier_load()
        doc.setdefault('held', {})
        io = io or GlacierIO(doc)
        io.doc = doc
        ups = _glacier_ups(now_dt)
        up, why = ups[glacier_hold.SPIN_DISK]
        # a hold waits for every disk its old files are on; switched off, everything is released
        ready = lambda e: all(ups.get(d, (True,))[0] for d in glacier_hold.entry_disks(e))  # noqa: E731
        if doc['held'] and (not HOLD_DISK1_UPGRADES or any(ready(e) for e in doc['held'].values())):
            out['release'] = dict(glacier_hold.release_pass(
                io, doc['held'], sleep=sleep,
                keep=_glacier_keep if not HOLD_DISK1_UPGRADES else (lambda h, e: not ready(e) or _glacier_keep(h, e))))
            _glacier_checked.clear()
        elif HOLD_DISK1_UPGRADES and not all(u for u, _ in ups.values()):
            down = [d for d, (u, _) in ups.items() if not u]
            prefixes = glacier_hold.load_disk_index(GLACIER_INDEX, now, GLACIER_INDEX_MAX_AGE_DAYS)
            if prefixes:
                labels = {'sonarr', 'radarr', *[lb.lower() for lb in UPGRADE_LANE_LABELS]}
                out['hold'] = dict(glacier_hold.hold_pass(io, doc['held'], prefixes, labels, _glacier_checked,
                                                                  path_map=GLACIER_PATH_MAP, hold_root=GLACIER_HOLD_ROOT,
                                                                  down=down))
                lk = dict(glacier_hold.link_pass(io, doc['held'], prefixes, GLACIER_HOLD_ROOT, GLACIER_PATH_MAP))
                if lk:
                    out['link'] = lk
        if out.get('hold') or out.get('release') or out.get('link'):
            _write_json_atomic(GLACIER_STATE, doc)
    if any(v for v in out.values()):
        log.info(f'[glacier] {glacier_hold.SPIN_DISK}={why} {out}')
    return out


def glacier_on_grab(data, source, io=None, sleep=time.sleep, now_dt=None):
    """OnGrab webhook: hold the download now when the item's current file is on disk1 and disk1 is down, so the
    completion poll cannot import it. Retries briefly while Deluge or the *arr's history catches up."""
    if not HOLD_DISK1_UPGRADES:
        return 'off'
    h = (data.get('downloadId') or '').lower()
    if source == 'Sonarr':
        ids = [e.get('id') for e in (data.get('episodes') or [])][:1]
    else:
        ids = [(data.get('movie') or {}).get('id')]
    if not h or not any(i is not None for i in ids):
        return 'no_ids'
    status = 'none'
    for attempt in range(max(GLACIER_GRAB_TRIES, 1)):
        with _glacier_lock:
            ups = _glacier_ups(now_dt)
            down = [d for d, (u, _) in ups.items() if not u]
            prefixes = glacier_hold.load_disk_index(GLACIER_INDEX, time.time(), GLACIER_INDEX_MAX_AGE_DAYS) if down else None
            if not prefixes:
                return 'inactive'
            doc = _glacier_load()
            doc.setdefault('held', {})
            io_ = io or GlacierIO(doc)
            io_.doc = doc
            status = glacier_hold.grab_hold(io_, doc['held'], prefixes, source, h, ids,
                                            path_map=GLACIER_PATH_MAP, down=down)
            if status == 'held':
                _write_json_atomic(GLACIER_STATE, doc)
        if status not in ('not_in_deluge', 'no_grab_history', 'lookup_failed') or attempt + 1 >= GLACIER_GRAB_TRIES:
            break
        sleep(GLACIER_GRAB_DELAY_S)
    log.info(f'[glacier] grab {h} {status}')
    return status


def glacier_startup(io=None):
    """Once at start: list leftover stopgap links and clear any with no live hold behind it. Counts only."""
    with _glacier_lock:
        doc = _glacier_load()
        if not (doc.get('held') or {}):
            return {}
        doc.setdefault('held', {})
        io = io or GlacierIO(doc)
        io.doc = doc
        out = dict(glacier_hold.reconcile(io, doc['held']))
        _write_json_atomic(GLACIER_STATE, doc)
    log.info(f'[glacier] startup {out}')
    return out


def glacier_scheduler():
    try:
        glacier_startup()
    except Exception as e:  # noqa: BLE001
        log.error(f'[glacier] startup failed: {type(e).__name__}')
    while True:
        try:
            if HOLD_DISK1_UPGRADES or _glacier_held_hashes():
                glacier_tick()
        except Exception as e:  # noqa: BLE001
            log.error(f'[glacier] tick failed: {type(e).__name__}')
        time.sleep(GLACIER_POLL_S)


# ── Watch hold: invisible upgrades (see watch_hold.py) ───────────────────────
# WATCH_HOLD=off|dry|on (default dry: reads and logs only). Logs carry counts and infohashes only.
WATCH_CFG = watch_hold.Cfg(mode=os.environ.get('WATCH_HOLD', watch_hold.DEFAULT_MODE),
                           quiet_min=os.environ.get('WATCH_HOLD_QUIET_MIN', watch_hold.QUIET_MIN),
                           stale_days=os.environ.get('WATCH_HOLD_STALE_DAYS', watch_hold.STALE_DAYS),
                           max_hours=os.environ.get('WATCH_HOLD_MAX_HOURS', watch_hold.MAX_HOURS),
                           at_pct=os.environ.get('WATCH_HOLD_AT_PCT', watch_hold.AT_PCT))
WATCH_HOLD_LABEL = watch_hold.HOLD_LABEL
WATCH_STATE = os.environ.get('WATCH_HOLD_STATE', '/data/watch_hold_state.json')
WATCH_POLL_S = float(os.environ.get('WATCH_HOLD_POLL_S', '15'))
WATCH_DISCOVER_EVERY = max(int(os.environ.get('WATCH_HOLD_DISCOVER_EVERY', '4')), 1)   # passes between queue reads
WATCH_FIND_NEW_S = float(os.environ.get('WATCH_HOLD_FIND_NEW_S', '600'))   # how long to wait for Plex to list the new file
WATCH_ALIGN_BIN = os.environ.get('WATCH_ALIGN_BIN', '/usr/local/bin/watch-align')  # ffmpeg under a name tierfs treats as background
WATCH_PROBE_BIN = os.environ.get('WATCH_PROBE_BIN', 'ffprobe')
_watch_lock = threading.RLock()
_watch_prep_lock = threading.Lock()   # one audio mapping at a time (scheduler and grab passes)
_watch_tls = threading.local()
_watch_checked = set()
_watch_last = {}
_watch_look = {'at': 0.0}             # the last 'watch hold needs a look' warning (hourly at most)


def _watch_load():
    try:
        with open(WATCH_STATE) as f:
            d = _json.load(f)
        d = d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        d = {}
    for k in ('held', 'tracked', 'seen', 'usenet'):
        if not isinstance(d.get(k), dict):
            d[k] = {}
    return d


_watch_doc = _watch_load()


def _watch_held_hashes():
    return set(_watch_doc.get('held') or {})


def _watch_label_guard(h, label):
    """True when `h` is held while someone streams it and another pass wants another label on it: the change
    is not applied, it is recorded as the label to restore on release."""
    if getattr(_watch_tls, 'bypass', False) or label == WATCH_HOLD_LABEL or h not in (_watch_doc.get('held') or {}):
        return False
    try:
        with _watch_lock:
            entry = (_watch_doc.get('held') or {}).get(h)
            if not entry:
                return False
            entry['label'] = label
            _write_json_atomic(WATCH_STATE, _watch_doc)
        return True
    except Exception:  # noqa: BLE001
        return False


SABNZBD_URL = os.environ.get('SABNZBD_URL', '')
SABNZBD_API_KEY = os.environ.get('SABNZBD_API_KEY', '')
SABNZBD_PATH_PAIRS = sab_hold.parse_path_map(os.environ.get('SABNZBD_PATH_MAP', ''))
SABNZBD_COMPLETE_DIR = os.environ.get('SABNZBD_COMPLETE_DIR', '')           # where SABnzbd writes completed jobs
SABNZBD_ARR_VISIBLE_DIR = os.environ.get('SABNZBD_ARR_VISIBLE_DIR', '')     # the same folder as the *arrs see it
SABNZBD_CATEGORIES = tuple(c for c in (os.environ.get('SABNZBD_CATEGORY_RADARR') or 'radarr',
                                       os.environ.get('SABNZBD_CATEGORY_SONARR') or 'sonarr') if c)
_sab_client = None


def _watch_sab():
    """The SABnzbd client for Usenet upgrades, or None when SABNZBD_URL and SABNZBD_API_KEY are not set."""
    global _sab_client
    if _sab_client is None and SABNZBD_URL and SABNZBD_API_KEY:
        _sab_client = sab_hold.Sab(SABNZBD_URL, SABNZBD_API_KEY)
    return _sab_client


class WatchIO(GlacierIO):
    """The I/O watch_hold needs: Plex (sessions, each user's view, progress and stream writes), the *arrs,
    Deluge, and ffmpeg/ffprobe for the audio mapping."""
    glacier_label = GLACIER_HOLD_LABEL
    USERS_TTL_S = 3600

    def __init__(self, doc):
        super().__init__(doc)
        self._users = (0.0, [])
        self._series = {}

    @staticmethod
    def to_local(p):
        return p

    def save(self, doc):
        _write_json_atomic(WATCH_STATE, doc)

    def torrents(self):
        deluge_login()
        out = dict(get_all_torrents())     # the shared snapshot; set_label invalidates it
        sab = _watch_sab()
        if sab is not None:
            try:
                out.update(sab_hold.rows(sab))
            except sab_hold.SabError as e:
                # a held Usenet download must not look gone just because SABnzbd did not answer: that
                # would drop its restore category from the state. Without one, Deluge goes on alone.
                with _watch_lock:
                    mine = [h for h in list((_watch_doc.get('held') or {})) + list((_watch_doc.get('tracked') or {}))
                            if sab_hold.is_usenet_id(h)]
                log.error(f'[watch] sabnzbd unreadable: {e}')
                if mine:
                    raise
        return out

    @staticmethod
    def _usenet_lane_member(h):
        """A Usenet upgrade the throttle tracks (USENET_UPGRADE_THROTTLE on). False when the throttle is off or
        the upgrade state can't be read (logged, type only): the caller's own step still runs."""
        if _usenet_throttle_sab() is None:
            return False
        try:
            return str(h).lower() in (_load_upgrade_state().get('usenet_lane') or {})
        except Exception as e:  # noqa: BLE001
            log.warning(f'[watch] upgrade state unreadable: {type(e).__name__}')
            return False

    def throttle_holds(self, h):
        """The Usenet upgrade throttle owns this job right now, so classify_usenet leaves it alone (no move, no
        resume): a grab handler is deciding it, or (throttle on) its drop is pending or a gate decision a restart
        interrupted is waiting to be run again (usenet_deciding in the state; usenet_retry_pending_drops). The
        in-memory mirror is checked first; the state file only for a job not in it. An unreadable state file holds
        only the jobs its last good read held (a new release must never wait on the upgrade state); after one, the
        file is not read again for USENET_STATE_BACKOFF_S (one warning a minute at most), so a torn file cannot slow
        every row of a tick, and the last good read answers meanwhile (R6X-1)."""
        h = str(h).lower()
        if usenet_deciding(h):
            return True
        if _offload_guard_on():
            with _usenet_memo_lock:
                if h in _offload_hold_mem:
                    return True
        if _usenet_throttle_sab() is None:
            return False
        with _usenet_memo_lock:
            if h in _usenet_pending_mem:
                return True
        if time.monotonic() < _usenet_state_bad_until[0]:
            with _usenet_memo_lock:
                return h in _usenet_last_held[0]
        try:
            st = _load_upgrade_state()
            held = frozenset(st.get('usenet_pending_drop') or {}) | frozenset(st.get('usenet_deciding') or {})
            with _usenet_memo_lock:
                _usenet_last_held[0] = held
            return h in held
        except Exception as e:  # noqa: BLE001
            _usenet_state_bad_until[0] = time.monotonic() + USENET_STATE_BACKOFF_S
            if _usenet_once_per('watch-state', 60):
                log.warning(f'[watch] upgrade state unreadable: {type(e).__name__}')
            with _usenet_memo_lock:
                return h in _usenet_last_held[0]

    def set_label(self, h, label):
        if sab_hold.is_usenet_id(h):
            sab = _watch_sab()
            if sab is None:
                raise RuntimeError('sabnzbd not configured')
            member = self._usenet_lane_member(h)      # read first: nothing after the move may raise
            sab.change_cat(h, label)       # the hold is a category, never a pause (a paused job cannot finish)
            # change_cat applies the new category's priority, which resumes a paused job when it differs (see
            # sab_hold.Sab.set_priority). A tracked upgrade that is running afterwards is put back to Low; a
            # paused one is left paused (Low is set when it is resumed). Best effort: a failure only logs.
            if member:
                try:
                    _, slot, _ = _usenet_slot(sab, str(h).lower())
                    _usenet_set_low(sab, h, slot)
                except Exception as e:  # noqa: BLE001
                    log.warning(f'[watch] Usenet upgrade {h}: Low priority not re-set: {type(e).__name__}')
            return
        _watch_tls.bypass = True
        try:
            super().set_label(h, label)
        finally:
            _watch_tls.bypass = False

    # -- Usenet: resume, import, forget, fail ---------------------------------------------------------------
    def resume(self, h):
        sab = _watch_sab()
        if sab is None:
            raise RuntimeError('sabnzbd not configured')
        if sab_hold.is_usenet_id(h) and self._usenet_lane_member(h):
            # A tracked upgrade runs at Low. In SABnzbd a priority change on a paused job also resumes it, so Low
            # is set first; the resume after it covers a job already at Low.
            try:
                sab.set_priority(h, USENET_LOW_PRIORITY)
            except Exception as e:  # noqa: BLE001
                log.warning(f'[watch] Usenet upgrade {h}: Low priority not set: {type(e).__name__}')
        sab.resume(h)

    def import_usenet(self, h, who, row):
        """Have the *arr import the completed folder with its own scan command, tied to the grab by the job's
        id as SABnzbd spells it. Move: the leftovers are deleted afterwards through SABnzbd."""
        sab = _watch_sab()
        path = sab_hold.to_arr(row.get('storage') or '', SABNZBD_COMPLETE_DIR, SABNZBD_ARR_VISIBLE_DIR)
        if sab is None or not path:
            raise RuntimeError('no completed folder to import')
        url, key = self._arrs[who]
        cmd = 'DownloadedMoviesScan' if who == 'Radarr' else 'DownloadedEpisodesScan'
        requests.post(f'{url}/api/v3/command', headers={'X-Api-Key': key},
                      json={'name': cmd, 'path': path, 'downloadClientId': sab.original_id(h), 'importMode': 'Move'},
                      timeout=20).raise_for_status()

    def arr_imported(self, who, h, held_entry):
        """The *arr's history shows an import for this download id, or (the id is not always kept on a scanned
        import) the file of an item it replaces is no longer the one recorded when the job was held."""
        _ids, imported = self.grab_ids(who, h)
        if imported:
            return True
        olds = (held_entry or {}).get('olds') or {}
        if not olds:
            return False
        cur = self.items(who, [int(k[1:]) for k in olds])
        if not any(k in cur and cur[k].get('old') != p for k, p in olds.items()):
            return False
        # a changed file alone may be another upgrade or a rename: the import (mode Move) also took the video out
        # of SABnzbd's folder, and only both together count, since the history entry and its files are deleted next
        if sab_hold.is_usenet_id(h) and _watch_sab() is None:
            return False                                # SABnzbd unreadable: not proven, asked again next pass
        return self.new_file(h) is None

    def forget_usenet(self, h):
        sab = _watch_sab()
        if sab is None:
            raise RuntimeError('sabnzbd not configured')
        sab.delete_history(h)

    def mark_failed(self, who, h):
        """Mark the grab of download `h` failed in the *arr's history, so it blocklists the release and searches
        again. Nothing to do (and no error) when the *arr has no grab record for it."""
        url, key = self._arrs[who]
        recs = self._get(who, '/api/v3/history', {'downloadId': h, 'pageSize': 50}) or {}
        recs = recs.get('records') if isinstance(recs, dict) else recs
        grab = next((r for r in (recs or []) if str(r.get('eventType') or '').lower() == 'grabbed'
                     and str(r.get('downloadId') or '').lower() == h and r.get('id') is not None), None)
        if grab is None:
            return False
        requests.post(f"{url}/api/v3/history/failed/{grab['id']}", headers={'X-Api-Key': key}, timeout=20).raise_for_status()
        return True

    # -- Plex --------------------------------------------------------------------------------------------
    def sessions(self):
        return watch_hold.parse_sessions(_plex_get('/status/sessions'), self.to_local)

    def users(self):
        at, users = self._users
        if not users or time.time() - at > self.USERS_TTL_S:
            users = move_list.list_users(_plex_for_move_list, _plextv_for_move_list, PLEX_TOKEN)
            self._users = (time.time(), users)
        return users

    def user_meta(self, token, key):
        md = ((_plex_for_move_list(f'/library/metadata/{key}', None, token) or {}).get('MediaContainer') or {}).get('Metadata') or []
        return md[0] if md else None

    def _sections(self, kind):
        secs = ((_plex_get('/library/sections') or {}).get('MediaContainer') or {}).get('Directory') or []
        return [s.get('key') for s in secs if s.get('type') == kind and s.get('key')]

    def plex_key(self, who, info, target=None):
        """ratingKey of the Plex item whose file is `target` (the item's old file by default): the *arr's title
        searched in the matching libraries, confirmed by the file name."""
        target, title = target or info.get('old'), info.get('title')
        if not title or not target:
            return None
        kind = 'movie' if who == 'Radarr' else 'show'
        for sec in self._sections(kind):
            found = ((_plex_get(f'/library/sections/{sec}/all', {'type': 1 if kind == 'movie' else 2, 'title': title})
                      or {}).get('MediaContainer') or {}).get('Metadata') or []
            for m in found:
                if kind == 'movie':
                    if watch_hold.find_part([m], target):
                        return str(m.get('ratingKey'))
                    continue
                leaves = ((_plex_get(f"/library/metadata/{m.get('ratingKey')}/allLeaves") or {})
                          .get('MediaContainer') or {}).get('Metadata') or []
                hit = watch_hold.find_part(leaves, target)
                if hit:
                    return str(hit[0].get('ratingKey'))
        return None

    def find_new(self, item, new_path):
        """ratingKey once Plex lists `new_path` (same item as the old file, or found again by title)."""
        end = time.time() + WATCH_FIND_NEW_S
        while True:
            try:
                key = item.get('plex')
                meta = self.user_meta(PLEX_TOKEN, key) if key else None
                if meta and watch_hold.find_part([meta], new_path):
                    return str(key)
                key = self.plex_key(item.get('who') or '', item.get('q') or {}, target=new_path)
                if key:
                    return key
            except Exception:  # noqa: BLE001
                pass
            if time.time() >= end:
                return None
            time.sleep(20)

    def _plex_user(self, method, path, params, token):
        r = requests.request(method, f'{PLEX_URL}{path}', params=params,
                             headers={'Accept': 'application/json', 'X-Plex-Token': token}, timeout=30)
        r.raise_for_status()

    def set_progress(self, token, key, ms):
        self._plex_user('GET', '/:/progress', {'key': key, 'identifier': 'com.plexapp.plugins.library',
                                               'time': int(ms), 'state': 'stopped'}, token)

    def set_streams(self, token, part_id, audio=None, subs=None):
        params = {'allParts': 1}
        if audio is not None:
            params['audioStreamID'] = audio
        if subs is not None:
            params['subtitleStreamID'] = subs
        self._plex_user('PUT', f'/library/parts/{part_id}', params, token)

    # -- the *arrs ---------------------------------------------------------------------------------------
    def who_of(self, h, label):
        if label.startswith('sonarr'):
            return 'Sonarr'
        if label.startswith('radarr'):
            return 'Radarr'
        if label == self.glacier_label:
            return ((_glacier_load().get('held') or {}).get(h) or {}).get('who')
        return None

    def grab_ids(self, who, h):
        """(item ids grabbed under download h, whether it was imported already) from the *arr's history."""
        recs = self._get(who, '/api/v3/history', {'downloadId': h, 'pageSize': 200}) or {}
        recs = recs.get('records') if isinstance(recs, dict) else recs
        recs = [r for r in (recs or []) if str(r.get('downloadId') or '').lower() == h]
        field = 'episodeId' if who == 'Sonarr' else 'movieId'
        ids = sorted({r.get(field) for r in recs if str(r.get('eventType') or '').lower() == 'grabbed'
                      and r.get(field) is not None})
        imported = any(str(r.get('eventType') or '').lower() == 'downloadfolderimported' for r in recs)
        return ids, imported

    def items(self, who, ids):
        """{item key: {'old': *arr path of its current file, 'title', ...}}; items without a file are left out."""
        out = {}
        for i in ids:
            if who == 'Sonarr':
                ep = self._get(who, f'/api/v3/episode/{i}') or {}
                if not ep.get('hasFile'):
                    continue
                path = (ep.get('episodeFile') or {}).get('path')
                if not path and ep.get('episodeFileId'):
                    path = (self._get(who, f"/api/v3/episodefile/{ep['episodeFileId']}") or {}).get('path')
                sid = ep.get('seriesId')
                if sid not in self._series:
                    self._series[sid] = (self._get(who, f'/api/v3/series/{sid}') or {}).get('title') if sid else None
                if path:
                    out[f'e{i}'] = {'old': path, 'title': self._series.get(sid), 'who': who}
            else:
                mv = self._get(who, f'/api/v3/movie/{i}') or {}
                path = (mv.get('movieFile') or {}).get('path') if mv.get('hasFile') else None
                if path:
                    out[f'm{i}'] = {'old': path, 'title': mv.get('title'), 'who': who}
        return out

    # -- files ---------------------------------------------------------------------------------------------
    def can_read_old(self, entry):
        for it in (entry.get('items') or {}).values():
            p = _relink_path(it.get('old'))
            if not p or not os.path.isfile(p):
                return False
        return True

    def new_file(self, h):
        """The download's biggest video file as a '/data/...' path, once it is complete on disk."""
        if sab_hold.is_usenet_id(h):
            sab = _watch_sab()
            return sab_hold.biggest_video(sab, h, SABNZBD_PATH_PAIRS) if sab is not None else None
        st = _deluge_rpc('core.get_torrent_status', [h, ['files', 'save_path', 'file_progress']]) or {}
        files, prog = st.get('files') or [], st.get('file_progress') or []
        best = None
        for n, f in enumerate(files):
            if os.path.splitext(f.get('path') or '')[1].lower() not in watch_hold.VIDEO_EXTS:
                continue
            if n < len(prog) and prog[n] < 1:
                continue
            if best is None or (f.get('size') or 0) > (best.get('size') or 0):
                best = f
        if not best:
            return None
        path = posixpath.join(st.get('save_path') or '', best['path'])
        local = _relink_path(path)
        return path if local and os.path.isfile(local) else None

    def probe(self, path):
        import subprocess
        r = subprocess.run([WATCH_PROBE_BIN, '-v', 'error', '-print_format', 'json', '-show_streams', '-show_format',
                            _relink_path(path)], capture_output=True, timeout=60)
        if r.returncode:
            raise RuntimeError('ffprobe failed')
        return _json.loads(r.stdout or b'{}')

    def read_pcm(self, path, index, start_s, dur_s):
        """Mono 8 kHz s16le of [start_s, start_s + dur_s) of one audio stream, decoded by ffmpeg run as
        watch-align (tierfs serves that name like the Plex scanner: no promote, no player priority)."""
        import subprocess
        sel = f'0:{index}' if index is not None else '0:a:0'
        r = subprocess.run([WATCH_ALIGN_BIN, '-nostdin', '-v', 'error', '-ss', f'{max(start_s, 0):.3f}',
                            '-t', f'{dur_s:.3f}', '-i', _relink_path(path), '-map', sel, '-vn', '-sn', '-dn',
                            '-ac', '1', '-ar', str(watch_hold.RATE), '-f', 's16le', '-'],
                           capture_output=True, timeout=180)
        if r.returncode:
            raise RuntimeError('ffmpeg failed')
        return r.stdout


_watch_io_obj = None


def _watch_io():
    global _watch_io_obj
    if _watch_io_obj is None:
        _watch_io_obj = WatchIO(_watch_doc)
    return _watch_io_obj


def _watch_log(what, counts, h=None):
    """Log non-empty counts, and the same counts only once per minute."""
    counts = {k: v for k, v in dict(counts).items() if v}
    if not counts:
        return
    key = (what, h, tuple(sorted(counts.items())))
    now = time.time()
    if _watch_last.get(key, 0) > now - 60:
        return
    _watch_last[key] = now
    if len(_watch_last) > 512:
        for k in [k for k, t in _watch_last.items() if t < now - 60]:
            _watch_last.pop(k, None)
    log.info(f"[watch] {WATCH_CFG.mode} {what}{' ' + h if h else ''} {counts}")


def watch_tick(io=None, now=None, discover_now=True):
    """One pass. The audio mapping (ffmpeg reads, up to a minute) runs on a copy outside _watch_lock, so the
    import gate, which the glacier release asks while holding _glacier_lock, is never held up by it. One
    mapping at a time: a pass that cannot take _watch_prep_lock maps nothing."""
    if WATCH_CFG.mode == 'off' and not _watch_doc.get('held'):
        return {}
    now = time.time() if now is None else now
    io = io or _watch_io()
    mine = _watch_prep_lock.acquire(blocking=False)
    try:
        due = []

        def later(h, _entry):
            if mine:
                due.append(h)
            return True                     # this pass's one mapping is taken (or another pass is mapping)

        with _watch_lock:
            deluge_login()
            c = watch_hold.tick(io, _watch_doc, WATCH_CFG, now, _watch_checked,
                                discover_now=discover_now, base_labels=('sonarr', 'radarr') + SABNZBD_CATEGORIES,
                                lane_labels=UPGRADE_LANE_LABELS, prep=later)
            job = (due[0], _json.loads(_json.dumps(_watch_doc['tracked'][due[0]]))) if due else None
        if job:
            try:
                watch_hold.prep_entry(io, job[0], job[1], now, WATCH_CFG, c)
            except Exception as e:  # noqa: BLE001
                log.error(f'[watch] mapping {job[0]} failed: {type(e).__name__}')
                c.bump('prep_failed')
            with _watch_lock:
                c.bump('maps_kept', watch_hold.merge_maps(_watch_doc, *job))
                io.save(_watch_doc)
    finally:
        if mine:
            _watch_prep_lock.release()
    _watch_log('tick', c)
    look = {k: c[k] for k in ('import_stuck', 'kept_untracked', 'resumed_unlisted', 'hold_failed') if c.get(k)}
    if look and _watch_look['at'] <= now - 3600:     # at most hourly, at warning level for the alerts
        _watch_look['at'] = now
        why = getattr(c, 'why', '')
        # hold_failed counts Deluge label failures too: the reason names its side (watch_hold sets it)
        log.warning(f'[watch] watch hold needs a look: {look}' + (f' ({why})' if why and 'hold_failed' in look else ''))
    return dict(c)


def watch_gate(h, now=None):
    """None when download `h` may be imported now; else why it waits. In dry mode it never waits (the reason
    is logged as what would have happened)."""
    if WATCH_CFG.mode == 'off':
        return None
    h = (h or '').lower()
    with _watch_lock:
        entry = (_watch_doc.get('tracked') or {}).get(h)
        if not entry:
            return None
        try:
            sessions = _watch_io().sessions()
        except Exception:  # noqa: BLE001
            sessions = []
        ok, why = watch_hold.ready(entry, _watch_doc.get('seen') or {}, sessions,
                                   time.time() if now is None else now, WATCH_CFG)
    if ok:
        return None
    if not WATCH_CFG.acts:
        _watch_log('gate', {'would_wait_' + why: 1}, h)
        return None
    _watch_log('gate', {'wait_' + why: 1}, h)
    return why


# ── Stream guard ──────────────────────────────────────────────────────────────
# Anything that deletes or pulls a library file out from under Plex asks first. A file a viewer is on (a live
# session, or seen in one within WATCH_HOLD_QUIET_MIN) is left alone and tried again on a later pass.
# STREAM_GUARD=on (default) | off.
STREAM_GUARD = (os.environ.get('STREAM_GUARD') or 'on').strip().lower() != 'off'


def stream_guard(fail_closed=True):
    """A predicate path -> True while a viewer is on that file, from one read of Plex's sessions. When Plex
    cannot be read every path is busy if `fail_closed`, else none is."""
    if not STREAM_GUARD:
        return lambda _p: False
    try:
        sessions = _watch_io().sessions()
    except Exception:  # noqa: BLE001
        sessions = None if fail_closed else []
    with _watch_lock:
        seen = dict(_watch_doc.get('seen') or {})
    now = time.time()
    return lambda p: watch_hold.busy([p], sessions, seen, now, WATCH_CFG.quiet_s)


def stream_busy(paths, fail_closed=True):
    playing = stream_guard(fail_closed)
    return any(playing(p) for p in paths or () if p)


def _glacier_keep(h, entry):
    """Glacier release waits while watch hold wants the download held, or while a viewer is on its stopgap
    link (dropping the link would end their stream). Plex unreadable: release as usual."""
    if watch_gate(h) is not None:
        return True
    if entry.get('link') and stream_busy([entry['link']], fail_closed=False):
        _watch_log('guard', {'glacier_link_playing': 1}, h)
        return True
    return False


def watch_on_grab(data, source, sleep=time.sleep):
    """OnGrab: look for the new download right away instead of on the next pass."""
    if WATCH_CFG.mode == 'off':
        return
    sleep(5)
    try:
        watch_tick()
    except Exception as e:  # noqa: BLE001
        log.error(f'[watch] grab tick failed: {type(e).__name__}')


def watch_on_import(data, source, io=None):
    """OnDownload (upgrade): carry resume points and audio/subtitle choices over to the new file."""
    if WATCH_CFG.mode == 'off':
        return {}
    h = (data.get('downloadId') or '').lower()
    ikeys = watch_hold.item_keys_of(source, data)
    new_path = ((data.get('episodeFile') if source == 'Sonarr' else data.get('movieFile')) or {}).get('path')
    if not h or not ikeys or not new_path:
        return {}
    with _watch_lock:
        entry = (_watch_doc.get('tracked') or {}).get(h)
        entry = _json.loads(_json.dumps(entry)) if entry else None
    if not entry:
        _watch_log('import', {'untracked': 1}, h)
        return {}
    try:
        c = watch_hold.after_import(io or _watch_io(), entry, ikeys, new_path, WATCH_CFG)
    except Exception as e:  # noqa: BLE001
        log.error(f'[watch] import {h} failed: {type(e).__name__}')
        c = {}
    with _watch_lock:
        watch_hold.drop_items(_watch_doc, h, ikeys)
        _write_json_atomic(WATCH_STATE, _watch_doc)
    _watch_log('import', c, h)
    return dict(c)


def watch_startup(io=None):
    """Once at start: load state, drop holds no longer in Deluge, log the Plex settings the invisible upgrade
    leans on (intro/credit markers, preview thumbnails, loudness: values only)."""
    with _watch_lock:
        _watch_doc.clear()
        _watch_doc.update(_watch_load())
        out = {}
        if _watch_doc['held']:
            deluge_login()
            out = dict(watch_hold.reconcile(io or _watch_io(), _watch_doc))
    prefs = {}
    try:
        for s in ((_plex_get('/:/prefs') or {}).get('MediaContainer') or {}).get('Setting') or []:
            if s.get('id') in ('GenerateIntroMarkerBehavior', 'GenerateCreditsMarkerBehavior', 'GenerateBIFBehavior',
                               'LoudnessAnalysisBehavior'):
                prefs[s['id']] = s.get('value')
    except Exception:  # noqa: BLE001
        prefs = {'unreadable': True}
    log.info(f'[watch] mode={WATCH_CFG.mode} held={len(_watch_doc["held"])} tracked={len(_watch_doc["tracked"])} '
             f'startup={out} plex_prefs={prefs}')
    return out


def watch_scheduler():
    try:
        watch_startup()
    except Exception as e:  # noqa: BLE001
        log.error(f'[watch] startup failed: {type(e).__name__}')
    n = 0
    while True:
        try:
            watch_tick(discover_now=n % WATCH_DISCOVER_EVERY == 0)   # the *arr queues every minute, sessions every pass
        except Exception as e:  # noqa: BLE001
            log.error(f'[watch] tick failed: {type(e).__name__}')
        n += 1
        time.sleep(WATCH_POLL_S)


def maintenance_scheduler():
    """Every 6 hours: heal errored torrents, then look for duplicate library
    folders. Shares one thread because the dupe scan is scandir-only (sizes
    are computed for hits only), so it costs nothing to run on the same tick
    as the error scan rather than owning a fifth scheduler."""
    while True:
        try:
            deluge_error_repair()
        except Exception as e:
            log.error(f'Deluge error repair failed: {e}')
        try:
            duplicate_folder_scan()
        except Exception as e:
            log.error(f'Duplicate folder scan failed: {e}')
        try:
            library_seed_audit()
        except Exception as e:
            log.error(f'Library seed audit failed: {e}')
        try:
            episode_retention_tick()
        except Exception as e:
            log.error(f'Episode retention failed: {e}')
        try:
            downloads_audit_tick()
        except Exception as e:
            log.error(f'Downloads audit failed: {e}')
        try:
            abandoned_audit_tick()
        except Exception as e:
            log.error(f'Abandoned audit failed ({type(e).__name__})')
        try:
            unregistered_sweep_tick()
        except Exception as e:
            log.error(f'Unregistered sweep failed: {e}')
        time.sleep(DELUGE_REPAIR_INTERVAL)


def sort_ids_by_year_desc(items):
    """Order release items by effective release year, newest first.

    Effective year is the item's 'year' when truthy, else the first four
    characters of its 'firstAired' string parsed as an int when those are
    digits, else 0. Zero-effective-year items sort last; ties within a year
    keep their original input order (stable). The input list is not mutated."""

    def _effective_year(item):
        y = item.get('year')
        if y:
            return int(y)
        aired = str(item.get('firstAired') or '')[:4]
        if len(aired) >= 4 and aired.isdigit():
            return int(aired)
        return 0

    def _key(item):
        year = _effective_year(item)
        return (year == 0, -year)

    return sorted(items, key=_key)


RECENT_YEAR_WINDOW = 1


def _is_recent_year(year, now=None):
    if now is None:
        now = datetime.now(timezone.utc)
    try:
        y = int(str(year).strip())
    except (TypeError, ValueError):
        return False
    return y >= now.year - RECENT_YEAR_WINDOW


if __name__ == '__main__':
    # Late-gate threads do not survive a restart: forget pending upgrade grabs, the rules action stands.
    if llm_advisor is not None:
        try:
            dropped = llm_advisor.drop_pending('upgrade_gate')
            if dropped:
                log.info(f'[llm] dropped {dropped} pending upgrade_gate decision(s) at startup; rules action stands')
                record_activity('llm-pending-dropped', f'{dropped} pending upgrade_gate decision(s) dropped at restart')
        except Exception as e:  # noqa: BLE001
            log.debug(f'[llm] pending cleanup failed: {e}')
    port = int(os.environ.get('PORT', 9876))
    log_alert_reach()
    log.info(f'Starting arr-webhook listener on port {port}')
    log.info(f'Superseded torrents will be auto-removed after {SEED_DAYS} days of seeding')
    if _usenet_throttle_on() and not (SABNZBD_URL and SABNZBD_API_KEY):
        log.warning('usenet upgrade throttle inactive: SABnzbd not configured')
    init_share_db()
    t = threading.Thread(target=cleanup_scheduler, daemon=True)
    t.start()
    t2 = threading.Thread(target=monthly_search_scheduler, daemon=True)
    t2.start()
    threading.Thread(target=needs_you_scheduler, daemon=True).start()
    t3 = threading.Thread(target=priority_scheduler, daemon=True)
    t3.start()
    t4 = threading.Thread(target=import_blocked_scheduler, daemon=True)
    t4.start()
    threading.Thread(target=seedbox_standdown_scheduler, daemon=True).start()
    t5 = threading.Thread(target=auto_rescue_scheduler, daemon=True)
    t5.start()
    t6 = threading.Thread(target=maintenance_scheduler, daemon=True)
    t6.start()
    t7 = threading.Thread(target=stalled_seed_scheduler, daemon=True)
    t7.start()
    t8 = threading.Thread(target=tracker_stall_scheduler, daemon=True)
    t8.start()
    t9 = threading.Thread(target=activity_log_trim_scheduler, daemon=True)
    t9.start()
    t10 = threading.Thread(target=queue_dupe_cleanup_scheduler, daemon=True)
    t10.start()
    t11 = threading.Thread(target=restore_moved_scheduler, daemon=True)
    t11.start()
    t12 = threading.Thread(target=rar_extract_scheduler, daemon=True)
    t12.start()
    t13 = threading.Thread(target=arr_health_scheduler, daemon=True)
    t13.start()
    t14 = threading.Thread(target=seed_retire_scheduler, daemon=True)
    t14.start()
    t15 = threading.Thread(target=stuck_downloads_scheduler, daemon=True)
    t15.start()
    t16 = threading.Thread(target=glacier_scheduler, daemon=True)
    t16.start()
    t17 = threading.Thread(target=watch_scheduler, daemon=True)
    t17.start()
    t18 = threading.Thread(target=seed_activity_scheduler, daemon=True)
    t18.start()
    t19 = threading.Thread(target=seedbox_pull_scheduler, daemon=True)
    t19.start()
    t20 = threading.Thread(target=plex_digest_scheduler, daemon=True)
    t20.start()
    app.run(host='0.0.0.0', port=port, threaded=True)
