"""Plex tiering errors for the home queue's daily email digest. Pure logic plus one HTTP POST (like seed_activity.py);
arr-webhook.py reads its activity log, calls these, and runs the hourly thread.

Why: the tiering runner's alerts land in the activity log (category tiering-alert, one line `<kind> id=...`). The
queue builds one digest email a day, at 05:07 covering yesterday, and takes a few count lines per app:
POST {DIGEST_QUEUE_URL}/api/digest-lines  {"app": "plex", "day": "YYYY-MM-DD", "lines": [...], "needs_you": true}
with "Authorization: Bearer {DIGEST_QUEUE_TOKEN}". At most 10 lines of 200 characters; the last POST for a day wins.
Errors go in, below the day's status: the runner's one `digest_status` alert (tiering/offload/daystatus.py) becomes 2 to 4
lines at the top (offloaded, movies back, upgrades), and needs_you is true only when there are error lines. Every alert kind the tiering code can send is in ERROR_KINDS (something failed or a person must act)
or INFO_KINDS (done, recovered, by design, retrying); tests/unit/test_plex_digest.py fails when a new kind is in neither.

Privacy: an error line is `<phrase>: <count>` (a fixed phrase from PHRASES), a status line fixed words and capped counts (and a
backfill list's label, letters only); nothing else (no ids, titles, paths, reasons). A kind in neither set is never
printed by name (an unknown name could carry anything); it is counted under "unclassified alert kinds". The queue
refuses a line with an "@", a currency sign or word, an amount like 12.99 or six digits in a row, so counts are capped.
Nothing here logs the URL or the token."""
import datetime as dt
import hashlib
import json
import logging
import os
import re
import time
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
    'seeded_out_stopped',
    'swap_proof_failed', 'swap_proof_missing', 'swap_proof_no_undo', 'swap_proof_undo_refused', 'swap_unproven',
    'swap_proof_original',
    'swap_queue_halt', 'swap_queue_plan', 'swap_queue_quality', 'swap_upload_lost',
    'altmount_suspect', 'altmount_unreachable',
    'arr_detach_unrecorded', 'arr_detached_stuck', 'arr_guard_unmatched', 'arr_import_stuck',
    'auto_switch_mapping_failed', 'auto_switch_no_player_control', 'auto_switch_no_restore_path',
    'auto_switch_unconfirmed',
    'bad_chunk',
    'demote_failed', 'demote_gave_up', 'demote_lock_held',
    'first_minutes_mass',
    'history_shrunk',
    'l_gone', 'l_gone_mass', 'l_missing', 'l_shuffle', 'l_superseded_mass',
    'live_rebuild_failed', 'live_rebuild_held', 'live_rebuild_started',
    'local_file_damaged',
    'lost_file', 'lost_l_missing', 'lost_no_way_back', 'lost_recover_blocked', 'mass_loss',
    'new_format',
    'no_full_backup',
    'nzb_corrupt', 'nzb_list_problem', 'nzb_repeat_stopped',
    'orphan_l_incomplete',
    'parity_repair_failed',
    'promote_disk_full', 'promote_failed', 'promote_gave_up', 'promote_lock_held', 'promote_short_remote', 'promote_stub_unrepairable',
    'promote_stuck', 'promote_worker_died', 'promote_write_error',
    'provider_silent',
    'redownload_failed', 'redownload_stalled',
    'register_failed', 'remote_read_fault', 'restore_failed', 'restub_unreadable', 'runner_crash_loop',
    'slot_timeout',
    'slowpull_refused', 'slowpull_stuck',
    'substitute_arr_unsettled', 'substitute_hash_failed', 'substitute_hash_gave_up', 'substitute_plex_unsettled',
    'swap_stuck',
    'tierfs_mount_dead',
    'weekly_failed',
})

# What the owner reads for each error kind in the email (no id, title, path or reason ever goes in these).
PHRASES = {
    'seeded_out_stopped': "automatic removal of seeded-out torrents stopped itself: a check after a removal failed",
    'swap_proof_failed': "a replaced file failed its check and the original was put back",
    'swap_proof_missing': "a replaced file has pieces no Usenet provider holds (the original stays)",
    'swap_proof_no_undo': "a replaced file failed its check and the original could not be put back by itself",
    'swap_proof_original': "a replaced file cannot be checked against its original, whose start cannot be read (the original stays)",
    'swap_proof_undo_refused': "a replaced file failed its check and putting the original back was refused",
    'swap_unproven': "a replaced file is still unproven 10 days after the swap (the original stays)",
    'swap_queue_halt': "the replacement queue stopped itself",
    'swap_queue_plan': "the plan of the replacement queue cannot be read",
    'swap_queue_quality': "the quality of a replaced file could not be set in Radarr or Sonarr",
    'swap_upload_lost': "a replaced file's release disappeared from Usenet",
    'altmount_suspect': "AltMount failed an upload our own checks passed (title skipped tonight, not retried)",
    'altmount_unreachable': "AltMount could not be reached during the nightly offload (runner retried)",
    'arr_detach_unrecorded': "a title was detached from its arr but the detach was not recorded (runner dropped the tracking)",
    'arr_detached_stuck': "a title detached from its arr could not be relinked (needs a look)",
    'arr_guard_unmatched': "the arr guard could not match a file to an arr item (needs a look)",
    'arr_import_stuck': "an arr import for an offloaded title stayed stuck (runner gave up waiting)",
    'auto_switch_mapping_failed': "auto-switch of a player to the local copy failed: path mapping did not work",
    'auto_switch_no_player_control': "auto-switch of a player to the local copy failed: no way to control the player",
    'auto_switch_no_restore_path': "auto-switch of a player to the local copy failed: no restore path found",
    'auto_switch_unconfirmed': "auto-switch of a player to the local copy was not confirmed",
    'bad_chunk': "a read of an offloaded file hit a bad chunk (the runner may restore the local copy)",
    'demote_failed': "offloading a title (demote) failed",
    'demote_gave_up': "offloading a title (demote) has failed for hours (on the needs-you page)",
    'promote_gave_up': "restoring a title (promote) has failed for hours (on the needs-you page)",
    'demote_lock_held': "an offload (demote) has waited for hours on a busy file lock",
    'first_minutes_mass': "many offloaded files lack a piece of their first minutes on Usenet: none of them is replaced until a person looked",
    'history_shrunk': "the tiering history shrank unexpectedly (needs a look)",
    'l_gone': "offloaded title's library file went missing (the runner asks the arr whether it was upgraded or deleted)",
    'l_gone_mass': "many library files went missing at once (looks like a missing disk or a library move)",
    'l_missing': "offloaded title's library file is missing and the arr cannot be asked",
    'l_shuffle': "a library file was moved to another path while its stub still points at the old one",
    'l_superseded_mass': "many titles lost their library file in one pass (none retired as upgraded)",
    'live_rebuild_failed': "a stretch of a file being watched is on no Usenet copy and could not be rebuilt from another release: playback stops there",
    'live_rebuild_held': "rebuilding a stretch of a file being watched is held up: the viewer may be waiting (a live_rebuild_failed follows if it never goes on)",
    'live_rebuild_started': "a stretch of a file being watched is on no Usenet copy: it is being rebuilt from another release ahead of the viewer (a live_rebuild_failed follows if that fails)",
    'local_file_damaged': "a local file failed its integrity check (marked damaged)",
    'lost_file': "an offloaded title's file is lost and is not re-downloaded automatically",
    'lost_l_missing': "a lost title's library file is missing during recovery",
    'lost_no_way_back': "a lost title cannot be re-downloaded (no way back)",
    'lost_recover_blocked': "a recovered copy reads fine but the library file cannot be put back (retried later)",
    'mass_loss': "many titles were lost at once; re-downloads paused at the nightly limit",
    'new_format': "new file format the offload cannot handle (ask Claude to build it)",
    'no_full_backup': "movies stay partly on disk: no backup on record is as good as the file",
    'nzb_corrupt': "a stored NZB does not parse (the lost copy is judged by a read alone)",
    'orphan_l_incomplete': "an orphan stub was kept because its library file is incomplete",
    'parity_repair_failed': "lost articles of an offloaded file could not be rebuilt from its PAR2 recovery data (the file fails as before)",
    'promote_disk_full': "restoring a title (promote) stalled: not enough free disk space",
    'promote_failed': "restoring a title (promote) failed",
    'promote_lock_held': "a restore (promote) has waited for hours on a busy file lock",
    'promote_short_remote': "restoring a title (promote) found the remote copy short (the runner may restore the local copy)",
    'promote_stub_unrepairable': "restoring a title (promote) stalled: its stub is damaged and cannot be rebuilt",
    'promote_stuck': "a restore (promote) has been running far too long",
    'promote_worker_died': "the restore (promote) worker crashed",
    'promote_write_error': "restoring a title (promote) stalled: could not write to the local disk",
    'provider_silent': "a Usenet account refused the login, is out of quota or did not answer two nights running",
    'redownload_failed': "a re-download of a lost title failed (no arr item holds the file; retried later)",
    'redownload_stalled': "a re-download of a lost title is stalled after repeated searches",
    'register_failed': "registering an offloaded title failed",
    'remote_read_fault': "an uploaded file read back wrong from AltMount (playback would fail too)",
    'restore_failed': "restoring a title's local copy failed",
    'restub_unreadable': "rebuilding a stub failed: the file could not be read",
    'runner_crash_loop': "the tiering runner keeps crashing (files with a local head and tail still play)",
    'slot_timeout': "a read of an offloaded file timed out waiting for a download slot",
    'slowpull_refused': "a slow download of a smaller release was refused; the old file stays (needs a look)",
    'nzb_list_problem': "the list of downloaded NZBs is gone, empty or not writable, so no NZB is downloaded",
    'nzb_repeat_stopped': "one NZB was downloaded twice from a search site, so downloads from it stopped (delete nzb-brake to clear)",
    'slowpull_stuck': "a slow download of a smaller release has waited for hours without going on (needs a look)",
    'substitute_arr_unsettled': "a substitute copy never settled in the arr (runner gave up)",
    'substitute_hash_failed': "building the hash for a substitute copy failed",
    'substitute_hash_gave_up': "hashing a substitute copy failed repeatedly (the runner asks again, seldom)",
    'substitute_plex_unsettled': "a substitute copy never showed up in Plex (runner gave up)",
    'swap_stuck': "a swap its journal can neither finish nor undo has lasted for hours (a library file may point at nothing; needs a look)",
    'tierfs_mount_dead': "the tierfs mount stopped answering",
    'weekly_failed': "the weekly tiering job failed (offloads stay blocked until it succeeds)",
}

# Done, recovered, by design, or retrying on its own.
INFO_KINDS = frozenset({
    'alert_test',
    'swap_proof_partial',  # one provider lacks articles, another has them: the original stays and the proof is tried again
    'needs_you_closed',
    'auto_switch',
    'background_replace', 'background_replace_failed',  # a failed try changes nothing and is retried in 6 hours
    'bg_budget_spent',
    'demote_retrying',
    'digest_status',  # the day's counts: status_lines, not an error line
    'lost_recovered',
    'orphan_stubs_removed',
    'parity_repaired',
    'promote_retrying',
    'redownload_done', 'redownload_requested',
    'restore_done',
    'takeover_orphan',  # the arr upgraded or deleted the file; the runner cleans up the stub by itself
})

_KIND_RE = re.compile(r'[a-z0-9_]{1,64}\Z')
# exactly what daystatus.py writes, about the day in its id (it is sent just after that day's midnight)
_STATUS_RE = re.compile(
    r'digest_status id=(\d{4}-\d\d-\d\d) \(movies=(\d{1,9}) episodes=(\d{1,9}) gb=(\d{1,9}) failed=(\d{1,9}) files=(\d{1,9}) '
    r'freed_gb=(\d{1,9}) swaps=(\d{1,9}) swaps_total=(\d{1,9}) new_gb=(\d{1,9})((?: [A-Za-z_]{1,20}=\d{0,9}/\d{1,9}/\d{1,9}){0,2})(?: back_files=(\d{1,9}) back_gb=(\d{1,9}))?(?: nzb_taken=(\d{1,9}))?\)\Z',
    re.ASCII)
_MONEY_RE = re.compile(r'\b(?:usd|eur|gbp|dollars?)\b', re.I)  # the queue refuses the whole day for one such word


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


def _size(gb):
    return f'{gb / 1000:.1f} TB' if gb >= 1000 else f'{gb} GB'


def status_lines(entries, day):
    """The status lines of `day` ('YYYY-MM-DD') from its newest well-formed digest_status entry (the log is oldest
    first), or [] when it has none."""
    m = None
    for e in entries:
        if isinstance(e, dict) and e.get('category') == CATEGORY:
            hit = _STATUS_RE.match(str(e.get('summary')))
            if hit and hit[1] == day:
                m = hit
    if m is None:
        return []
    movies, episodes, gb, failed, files, freed, swaps, swapped, new = (min(int(x), MAX_COUNT) for x in m.groups()[1:10])
    out = [f'Offloaded: {movies} movies and {episodes} episodes, {_size(gb)} yesterday' + (f', {failed} failed' if failed else '')
           + f' (total {files} files, {_size(freed)} freed)']
    for item in m[11].split():
        label, counts = item.replace('_', ' ').split('=')
        more, back, want = (x and min(int(x), MAX_COUNT) for x in counts.split('/'))
        if not _MONEY_RE.search(label):
            out.append(f'{label}: ' + (f'{more} came back yesterday, ' if more != '' else '') + f'{back} of {want} are back')
    back = min(int(m[12] or 0), MAX_COUNT)  # put back on disk for watching: not new copies, so not under the 100 GB a day
    return out + [f'Movie upgrades: {swaps} yesterday, {swapped} in all, {_size(new)} of new copies'
                  + (f'; {back} files ({_size(min(int(m[13]), MAX_COUNT))}) put back for watching' if back else '')
                  + (f'; {min(int(m[14]), MAX_COUNT)} files wait: Radarr/Sonarr took their NZB from the site' if m[14] and int(m[14]) else '')]


def lines_for_day(entries, day, tz=None, naive_tz=None, room=MAX_LINES):
    """Count lines (at most `room`) for the tiering-alert errors of one local day.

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
    if len(ranked) + extra > room:
        keep = room - extra - 1
        other = sum(n for _, n in ranked[keep:])
        ranked = ranked[:keep]
    out = [f'{PHRASES[k]}: {min(n, MAX_COUNT)}' for k, n in ranked]
    if other:
        out.append(f'other error kinds: {min(other, MAX_COUNT)}')
    if unclassified:
        out.append(f'unclassified alert kinds: {min(unclassified, MAX_COUNT)}')
    return out


SCAN_STALE_DAYS = 7
SCAN_WHY = {'private': 'the repo is not confirmed private', 'guard': 'a safety check refused the update',
            'fetch': 'GitHub not reachable', 'push': 'GitHub refused the push', 'commit': 'commit failed',
            'remote': 'the repo address is not the expected one', 'setup': 'key or clone missing', 'crash': 'the export stopped'}


def scan_repo_lines(path, now_ts=None):
    """Lines about the private scan-data repo's automatic update, from the status file the server's update script writes
    ({"ts", "code", "backup", ...}): one when its last run failed (fixed phrase from SCAN_WHY, never the file's own text), one when no run
    finished for SCAN_STALE_DAYS days. A missing or unreadable file gives nothing (not installed yet)."""
    try:
        with open(path) as f:
            st = json.load(f)
        ts = float(st['ts'])
    except (OSError, ValueError, KeyError, TypeError):
        return []
    now_ts = time.time() if now_ts is None else now_ts
    out = []
    if st.get('code'):
        out.append(f"Scan data repo: last update failed ({SCAN_WHY.get(st['code'], 'unknown reason')})")
    days = int((now_ts - ts) // 86400)
    if days >= SCAN_STALE_DAYS:
        out.append(f'Scan data repo: no update for {min(days, 99)} days')
    try:  # the newest Plex backup the script saw: Plex has stopped writing them
        age = int((now_ts - dt.datetime.strptime(str(st['backup']), '%Y-%m-%d').replace(tzinfo=dt.timezone.utc).timestamp()) // 86400)
        if age >= SCAN_STALE_DAYS:
            out.append(f'Scan data repo: newest Plex backup is {min(age, 99)} days old')
    except (KeyError, ValueError):
        pass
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


def tick(entries, now, state_path, env=None, post_fn=post, tz=None, naive_tz=None, scan_status=None, now_ts=None):
    """One hourly pass: for yesterday and today (now's days in tz), POST the lines when there are some and they differ
    from what was last sent for that day. Returns the days sent. Does nothing unless both env vars are set."""
    env = os.environ if env is None else env
    if not enabled(env):
        return []
    now = _in_zone(now, tz, naive_tz)
    state = load_state(state_path)
    scan = scan_repo_lines(scan_status, now_ts) if scan_status else []
    sent = []
    for back in (1, 0):
        day = (now - dt.timedelta(days=back)).date().isoformat()
        status = status_lines(entries, day)
        mine = scan if back == 0 else []  # the state of now belongs in today's digest only
        errors = mine + lines_for_day(entries, day, tz, naive_tz, MAX_LINES - len(status) - len(mine))
        lines = status + errors
        if not lines or state.get(day) == _fingerprint(lines):
            continue
        if post_fn(env['DIGEST_QUEUE_URL'], env['DIGEST_QUEUE_TOKEN'], day, lines, needs_you=bool(errors)):
            state[day] = _fingerprint(lines)
            sent.append(day)
    new = {d: state[d] for d in sorted(state)[-KEEP_STATE_DAYS:]}
    if sent or new != state:
        save_state(state_path, new)
    return sent
