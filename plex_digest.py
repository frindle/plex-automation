"""Plex tiering errors for the home queue's daily email digest. Pure logic plus one HTTP POST (like seed_activity.py);
arr-webhook.py reads its activity log, calls these, and runs the hourly thread.

Why: the tiering runner's alerts land in the activity log (category tiering-alert, one line `<kind> id=...`). The
queue builds one digest email a day, at 05:07 covering yesterday, and takes a few count lines per app:
POST {DIGEST_QUEUE_URL}/api/digest-lines  {"app": "plex", "day": "YYYY-MM-DD", "lines": [...], "needs_you": true}
with "Authorization: Bearer {DIGEST_QUEUE_TOKEN}". At most 10 lines of 200 characters; the last POST for a day wins.
Only ERRORS go in. Every alert kind the tiering code can send is in ERROR_KINDS (something failed or a person must act)
or INFO_KINDS (done, recovered, by design, retrying); tests/unit/test_plex_digest.py fails when a new kind is in neither.

Privacy: a line is `<kind>: <count>` and nothing else (no ids, titles, paths, reasons). A kind in neither set is never
printed by name (an unknown name could carry anything); it is counted under "unclassified alert kinds". The queue
refuses a line with an "@", a currency sign or word, an amount like 12.99 or six digits in a row, so counts are capped.
Nothing here logs the URL or the token."""
import datetime as dt
import hashlib
import json
import logging
import os
import re
import urllib.error
import urllib.request

log = logging.getLogger('plex_digest')

APP = 'plex'
ROUTE = '/api/digest-lines'
TIMEOUT = 10
MAX_LINES = 10
MAX_COUNT = 99999  # a count must never reach six digits (the queue refuses a run of 6+ digits)
CATEGORY = 'tiering-alert'
KEEP_STATE_DAYS = 4

# Something failed, or a person must act. Dynamic kinds in the tiering code are listed expanded:
# {promote,demote}_{failed,lock_held} and auto_switch_{no_player_control,no_restore_path,mapping_failed,unconfirmed}.
ERROR_KINDS = frozenset({
    'altmount_suspect', 'altmount_unreachable',
    'arr_detach_unrecorded', 'arr_detached_stuck', 'arr_guard_unmatched', 'arr_import_stuck',
    'auto_switch_mapping_failed', 'auto_switch_no_player_control', 'auto_switch_no_restore_path',
    'auto_switch_unconfirmed',
    'bad_chunk',
    'demote_failed', 'demote_lock_held',
    'history_shrunk',
    'l_gone', 'l_gone_mass', 'l_missing', 'l_shuffle', 'l_superseded_mass',
    'local_file_damaged',
    'lost_file', 'lost_l_missing', 'lost_no_way_back', 'lost_recover_blocked', 'mass_loss',
    'nzb_corrupt',
    'orphan_l_incomplete',
    'promote_disk_full', 'promote_failed', 'promote_lock_held', 'promote_short_remote', 'promote_stub_unrepairable',
    'promote_stuck', 'promote_worker_died', 'promote_write_error',
    'redownload_failed', 'redownload_stalled',
    'register_failed', 'remote_read_fault', 'restore_failed', 'restub_unreadable', 'runner_crash_loop',
    'slot_timeout',
    'substitute_arr_unsettled', 'substitute_hash_failed', 'substitute_hash_gave_up', 'substitute_plex_unsettled',
    'tierfs_mount_dead',
    'weekly_failed',
})

# Done, recovered, by design, or retrying on its own.
INFO_KINDS = frozenset({
    'alert_test',
    'auto_switch',
    'background_replace', 'background_replace_failed',  # a failed try changes nothing and is retried in 6 hours
    'bg_budget_spent',
    'demote_retrying',
    'lost_recovered',
    'orphan_stubs_removed',
    'promote_retrying',
    'redownload_done', 'redownload_requested',
    'restore_done',
    'takeover_orphan',  # the arr upgraded or deleted the file; the runner cleans up the stub by itself
})

_KIND_RE = re.compile(r'[a-z0-9_]{1,64}\Z')


def _kind_of(entry):
    """The kind of one tiering-alert activity entry ('<kind> id=...'), or '' when it has none."""
    summary = entry.get('summary')
    if not isinstance(summary, str) or not summary.strip():
        return ''
    head = summary.split(None, 1)[0]
    return head if _KIND_RE.match(head) else ''


def _in_zone(t, tz, naive_tz=None):
    """t in tz. A naive t is in naive_tz, or in this machine's zone when naive_tz is None (the activity log writes
    naive local times, and arr-webhook's container runs on UTC while the queue's day is the host's). tz None: t as is
    when naive, else converted to this machine's zone."""
    if tz is None:
        return t.astimezone() if t.tzinfo is not None else t
    if t.tzinfo is None:
        t = t.replace(tzinfo=naive_tz) if naive_tz is not None else t.astimezone()
    return t.astimezone(tz)


def _local_day(ts, tz, naive_tz=None):
    """The calendar day (YYYY-MM-DD) of an entry's ts in tz, or ''."""
    try:
        t = dt.datetime.fromisoformat(str(ts))
    except ValueError:
        return ''
    return _in_zone(t, tz, naive_tz).date().isoformat()


def lines_for_day(entries, day, tz=None, naive_tz=None):
    """Count lines for the tiering-alert errors of one local day.

    entries: activity-log dicts (ts, category, summary). day: 'YYYY-MM-DD'. tz: the zone whose calendar day counts
    (the queue's, i.e. the host's), or None for this machine's; naive_tz: the zone of naive ts (None: this machine's). Returns [] when there were none. Most frequent kind first (ties by name), at most MAX_LINES: the
    kinds that do not fit are folded into 'other error kinds: N'. Kinds in neither set count under
    'unclassified alert kinds: N', never by name. Info kinds are ignored."""
    day = day.isoformat() if isinstance(day, (dt.date, dt.datetime)) else str(day)
    counts = {}
    unclassified = 0
    for e in entries:
        if not isinstance(e, dict) or e.get('category') != CATEGORY:
            continue
        if _local_day(e.get('ts'), tz, naive_tz) != day:
            continue
        kind = _kind_of(e)
        if kind in ERROR_KINDS:
            counts[kind] = counts.get(kind, 0) + 1
        elif kind in INFO_KINDS:
            continue
        else:
            unclassified += 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    extra = 1 if unclassified else 0
    other = 0
    if len(ranked) + extra > MAX_LINES:
        keep = MAX_LINES - extra - 1
        other = sum(n for _, n in ranked[keep:])
        ranked = ranked[:keep]
    out = [f'{k}: {min(n, MAX_COUNT)}' for k, n in ranked]
    if other:
        out.append(f'other error kinds: {min(other, MAX_COUNT)}')
    if unclassified:
        out.append(f'unclassified alert kinds: {min(unclassified, MAX_COUNT)}')
    return out


def enabled(env=None):
    env = os.environ if env is None else env
    return bool((env.get('DIGEST_QUEUE_URL') or '').strip() and (env.get('DIGEST_QUEUE_TOKEN') or '').strip())


def post(url, token, day, lines, needs_you=True, timeout=TIMEOUT, opener=None):
    """POST one day's lines. True when the queue took them. Never raises, never logs the URL or the token."""
    try:
        opener = opener or urllib.request.urlopen
        body = json.dumps({'app': APP, 'day': day, 'lines': list(lines), 'needs_you': bool(needs_you)}).encode()
        req = urllib.request.Request(
            url.strip().rstrip('/') + ROUTE, data=body, method='POST',
            headers={'Authorization': f'Bearer {token.strip()}', 'Content-Type': 'application/json'})
        with opener(req, timeout=timeout) as resp:
            status = getattr(resp, 'status', None) or resp.getcode()
        if 200 <= int(status) < 300:
            return True
        log.warning(f'[plex-digest] {day} not sent: HTTP {status}')
    except urllib.error.HTTPError as e:
        log.warning(f'[plex-digest] {day} not sent: HTTP {e.code}')
    except Exception as e:  # noqa: BLE001 -- the digest must never break the app; the type only, never the text
        log.warning(f'[plex-digest] {day} not sent: {type(e).__name__}')
    return False


def _fingerprint(lines):
    return hashlib.sha256('\n'.join(lines).encode()).hexdigest()[:16]


def load_state(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    try:
        tmp = path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(state, f)
        os.replace(tmp, path)
    except OSError as e:
        log.warning(f'[plex-digest] state write failed: {type(e).__name__}')


def tick(entries, now, state_path, env=None, post_fn=post, tz=None, naive_tz=None):
    """One hourly pass: for yesterday and today (now's days in tz), POST the lines when there are some and they differ
    from what was last sent for that day. Returns the days sent. Does nothing unless both env vars are set."""
    env = os.environ if env is None else env
    if not enabled(env):
        return []
    now = _in_zone(now, tz, naive_tz)
    state = load_state(state_path)
    sent = []
    for back in (1, 0):
        day = (now - dt.timedelta(days=back)).date().isoformat()
        lines = lines_for_day(entries, day, tz, naive_tz)
        if not lines or state.get(day) == _fingerprint(lines):
            continue
        if post_fn(env['DIGEST_QUEUE_URL'], env['DIGEST_QUEUE_TOKEN'], day, lines):
            state[day] = _fingerprint(lines)
            sent.append(day)
    new = {d: state[d] for d in sorted(state)[-KEEP_STATE_DAYS:]}
    if sent or new != state:
        save_state(state_path, new)
    return sent
