"""Sonarr/Radarr health automation. Four jobs, all from the arrs' own APIs:

1. Outages. An indexer, the download client or a root folder failing in Sonarr/Radarr health, an arr not
   answering, or Deluge not answering us, for OUTAGE_ALERT_MIN minutes sends one push. Recovery after a
   push sends one more. Short blips (Deluge restarts, the nightly appdata backup) never push.
   "No indexers available with RSS sync / Automatic Search / Interactive Search enabled" is a setting the
   owner chose, not an outage, so it is ignored.
   Self-heal: a condition seen for HEAL_AFTER_MIN minutes gets a fix attempt, at most one per HEAL_GAP
   seconds, before any push. Indexer problems: test all indexers (clears the backoff of those that pass),
   then ask for an RSS sync. Download client problems: test all download clients. Root folders, an arr not
   answering and Deluge get no action. The push and the recovery push say how many attempts were made.
2. Removed from TheTVDB/TMDb. A series or movie newly named by RemovedSeriesCheck/RemovedMovieCheck gets
   one push. Whatever is already flagged the first time an arr is read is recorded silently.
3. Broken library files: paths in the arrs' "Unable to parse media info from file" errors. A file whose
   arr record still has no media info is rescanned (read-only), then looked at again on a later pass at
   least CONFIRM_GAP later. Still broken means confirmed. Shadow mode (the default) only reports what it
   would do. With apply on: a source torrent still in Deluge gets one recheck first; otherwise, or when the
   recheck didn't fix it, the file is deleted through the arr and the episode/movie searched. At most
   MAX_REPLACE_PER_PASS per pass, only for monitored items, and nothing at all when more than MASS_LIMIT
   files look broken at once (that is a mount or ffprobe problem, not that many bad files).
   An offloaded file (a library symlink into tierfs, also while a promote runs) is never rescanned-deleted:
   a failed probe there is a tierfs/usenet problem. It is held as 'offloaded', which also means such
   files never count toward MASS_LIMIT. Instead, more than MASS_LIMIT offloaded files unreadable at once is
   the sign of a mount-wide outage: one push says the mount may be down, and nothing is replaced. An offload
   answer of "unknown" (the mount or path cannot be read) is kept apart from "offloaded": it only skips the
   file for this pass and never changes its stored state. The answer is asked again right before the
   Deluge recheck and before the delete. When a file stops being a symlink (promoted or restored) it starts
   over at 'new': rescan, confirm, only then act.
4. Stuck imports: a queue item that is importPending with "Not an upgrade" / "Not a Custom Format upgrade"
   for more than STUCK_PENDING_HOURS hours means the library already has a better file, so it will never
   import. With apply on it is removed from the arr's queue and blocklisted (so it is not grabbed again),
   and the torrent stays in the download client. Shadow mode only reports. At most MAX_REPLACE_PER_PASS
   per pass. importBlocked items are handled elsewhere.

The caller supplies an `io` object (see ArrHealthIO in arr-webhook.py) and a state dict it persists.
"""
import calendar
import re

OUTAGE_ALERT_MIN = 30
OUTAGE_STALE_SEC = 1800          # a condition not seen for this long starts its clock over
CONFIRM_GAP = 3600               # a broken file is confirmed only on a pass at least this much later
COPY_GRACE = 3600                # a file modified this recently may still be copying: leave it alone
MASS_LIMIT = 5
MAX_REPLACE_PER_PASS = 3
LOG_PAGE_SIZE = 500
HEAL_AFTER_MIN = 10              # a condition must last this long before a fix is tried (less than OUTAGE_ALERT_MIN)
HEAL_GAP = 900                   # at most one fix attempt per condition in this many seconds
STUCK_PENDING_HOURS = 24

OUTAGE_SOURCES = {
    'IndexerStatusCheck', 'IndexerLongTermStatusCheck', 'IndexerRssCheck', 'IndexerSearchCheck',
    'DownloadClientCheck', 'DownloadClientStatusCheck', 'RootFolderCheck',
}
REMOVED_SOURCES = {'RemovedSeriesCheck': 'TheTVDB', 'RemovedMovieCheck': 'TMDb'}
INDEXER_SOURCES = {'IndexerStatusCheck', 'IndexerLongTermStatusCheck', 'IndexerRssCheck', 'IndexerSearchCheck'}
CLIENT_SOURCES = {'DownloadClientCheck', 'DownloadClientStatusCheck'}
_NOT_UPGRADE = ('not a custom format upgrade', 'not an upgrade')
_REMOVED_RE = re.compile(r'([^,()]+?)\s*\((tvdbid|tmdbid)\s*(\d+)\)', re.I)
_MEDIAINFO_RE = re.compile(
    r'Unable to parse media info from file:\s*(/.+?\.(?:mkv|mp4|m4v|avi|ts|m2ts|wmv|mov|webm|mpe?g))(?=:|\s*$)', re.I)


def _mins(sec):
    return int(sec // 60)


def _label(key):
    who, _, what = key.partition(':')
    names = {
        'unreachable': f'{who} not answering', 'direct': 'Deluge not answering',
        'IndexerStatusCheck': f'{who} indexers failing', 'IndexerLongTermStatusCheck': f'{who} indexers failing',
        'IndexerRssCheck': f'{who} has no working RSS indexer', 'IndexerSearchCheck': f'{who} has no working search indexer',
        'DownloadClientCheck': f'{who} can\'t reach the download client',
        'DownloadClientStatusCheck': f'{who} download client failing', 'RootFolderCheck': f'{who} root folder missing',
    }
    return names.get(what, f'{who} {what}')


def advise_facts(event, who, what, minutes, active, site=''):
    """arr_health model facts: event kind, service, check name and minutes only. No titles, hosts or URLs."""
    return {'event': event, 'service': who.lower(), 'condition': what, 'minutes_down': minutes,
            'outage_alert_min': OUTAGE_ALERT_MIN, 'active_outages': active, 'site': site, 'rules_action': 'notify'}


def _advise(io, facts):
    """Hand the facts of a push that is about to go out to the caller's optional `advise` (log-only)."""
    fn = getattr(io, 'advise', None)
    if fn is None:
        return
    try:
        fn(facts)
    except Exception:  # noqa: BLE001
        pass


# ── 1. outages ────────────────────────────────────────────────────────────────

def health_conditions(who, items):
    """{key: message} for the health items that mean something is down."""
    out = {}
    for it in items or []:
        if not isinstance(it, dict):
            continue
        src = it.get('source') or ''
        if (it.get('message') or '').lower().startswith('no indexers available with'):
            continue   # RSS/search switched off on purpose: configuration, not an outage
        if src in OUTAGE_SOURCES and it.get('type') in ('error', 'warning'):
            out[f'{who}:{src}'] = it.get('message') or src
    return out


def _heal(io, who, what):
    """Try the safe fix for one condition. Each call is on its own: a failure never stops the next or the tick."""
    if what in INDEXER_SOURCES:
        calls = [('/api/v3/indexer/testall', None), ('/api/v3/command', {'name': 'RssSync'})]
    elif what in CLIENT_SOURCES:
        calls = [('/api/v3/downloadclient/testall', None)]
    else:
        return False
    for path, body in calls:
        try:
            io.post(who, path, body)   # testall answers with a list; nothing in it is needed
        except Exception as e:  # noqa: BLE001
            io.log(f'[arr-health] {who} self-heal call failed ({type(e).__name__})')
    return True


def outage_tick(io, state, now):
    """Read health from each arr (and Deluge), push sustained outages and their recoveries.
    Returns the health items per arr so the caller can run removed_tick on the same read."""
    current, health = {}, {}
    for who in io.services:
        try:
            items = io.get(who, '/api/v3/health')
        except Exception as e:  # noqa: BLE001
            current[f'{who}:unreachable'] = f'{who} is not answering ({type(e).__name__})'
            continue
        health[who] = items
        current.update(health_conditions(who, items))
    try:
        deluge_up = io.deluge_ok()
    except Exception:  # noqa: BLE001
        deluge_up = False
    if not deluge_up:
        current['Deluge:direct'] = 'Deluge is not answering plex-automation'

    outages = state.setdefault('outages', {})
    for key, msg in current.items():
        o = outages.get(key)
        if o is None or now - o.get('last_seen', 0) > OUTAGE_STALE_SEC:
            o = outages[key] = {'since': now, 'alerted': False}
        o['last_seen'], o['message'] = now, msg
        who, _, what = key.partition(':')
        if (what in INDEXER_SOURCES | CLIENT_SOURCES and now - o['since'] >= HEAL_AFTER_MIN * 60
                and now - o.get('heal_at', now - HEAL_GAP) >= HEAL_GAP):
            _heal(io, who, what)
            o['heal_at'], o['heals'] = now, o.get('heals', 0) + 1
            io.record('arr-health', f'{_label(key)}: self-heal attempt {o["heals"]}')
        if not o['alerted'] and now - o['since'] >= OUTAGE_ALERT_MIN * 60:
            _advise(io, advise_facts('outage', who, what, _mins(now - o['since']), len(current)))
            heals = o.get('heals', 0)
            tried = f'\nSelf-heal attempts so far: {heals}.' if heals else ''
            io.push(_label(key), f'{msg}\nDown for {_mins(now - o["since"])} min.{tried}')
            io.record('arr-health', f'{_label(key)} for {_mins(now - o["since"])} min: {msg}')
            o['alerted'] = True
    for key in [k for k in outages if k not in current]:
        o = outages.pop(key)
        if o.get('alerted'):
            took = _mins(now - o['since'])
            who, _, what = key.partition(':')
            _advise(io, advise_facts('recovered', who, what, took, len(current)))
            heals = o.get('heals', 0)
            extra = f', recovered after {heals} self-heal attempt(s)' if heals else ''
            io.push(f'{_label(key)}: recovered', f'Back after about {took} min{extra}.')
            io.record('arr-health', f'{_label(key)}: recovered after about {took} min{extra}')
    return health


# ── 2. removed from TheTVDB / TMDb ────────────────────────────────────────────

def removed_entries(items):
    """[(source_site, 'tvdbid'|'tmdbid', id, title)] named by the removed-series/movie health checks."""
    out = []
    for it in items or []:
        if not isinstance(it, dict) or it.get('source') not in REMOVED_SOURCES:
            continue
        site = REMOVED_SOURCES[it['source']]
        for m in _REMOVED_RE.finditer(it.get('message') or ''):
            title = re.sub(r'^\s*(Series|Movie)\s+', '', m.group(1)).strip()
            out.append((site, m.group(2).lower(), m.group(3), title))
    return out


def removed_tick(io, state, who, items):
    rem = state.setdefault('removed', {'baselined': [], 'seen': []})
    seen = set(rem['seen'])
    entries = removed_entries(items)
    first = who not in rem['baselined']
    for site, kind, ident, title in entries:
        key = f'{who}:{kind}:{ident}'
        if key in seen:
            continue
        seen.add(key)
        if first:
            continue
        _advise(io, advise_facts('removed', who, kind, 0, 0, site))
        io.push(f'{who}: removed from {site}',
                f'{title} ({kind} {ident}) no longer exists on {site}, so {who} can\'t refresh it. '
                f'Its files stay. It may have moved to a new {kind}.')
        io.record('arr-health', f'{who}: {title} ({kind} {ident}) was removed from {site}')
    if first:
        rem['baselined'].append(who)
    rem['seen'] = sorted(seen)


# ── 3. broken library files ───────────────────────────────────────────────────

def _escalate(component, error_class, signal, raw, fn):
    """Tell the escalation reporter (off unless ESCALATION_* is set, see tiering/offload/escalate.py).
    Never raises, so a failed report cannot fail the work that noticed the problem."""
    try:
        try:
            import escalate as mod  # copied beside the app in the image
        except ImportError:
            from tiering.offload import escalate as mod
        rep = mod.shared(component)
        if rep is not None:
            if isinstance(raw, str):  # a text shape, already free of titles and paths
                raw = mod._Label(raw)
            rep.note(error_class, signal, raw, fn=fn)
    except Exception:  # noqa: BLE001
        pass


def _drift_shape(message):
    """The message with its path left out: only the fixed words and the file extension stay."""
    m = re.search(r'(\.[A-Za-z0-9]{1,5})(?=:|\s*$)', message or '')
    return 'unable to parse media info from file x' + (' ' + m.group(1).lower() if m else '')


def _note_mediainfo_drift(recs, state):
    """A 'could not parse media info' record that _MEDIAINFO_RE misses is a parse fault of ours (a broken
    file is the media's fault and matches). Each record is noted once: only those newer than the last one
    noted (kept in state), so re-reading the same log page on every pass does not re-count it."""
    seen = state.get('drift_seen') or ''
    newest = seen
    for r in recs or []:
        msg = (r or {}).get('message') or ''
        t = (r or {}).get('time') or ''
        if 'unable to parse media info' not in msg.lower() or _MEDIAINFO_RE.search(msg):
            continue
        if t <= seen:
            continue
        newest = max(newest, t)
        _escalate('mediainfo', 'parse', 'mediainfo-format-drift', _drift_shape(msg), 'mediainfo_error_paths')
    if newest != seen:
        state['drift_seen'] = newest


def mediainfo_error_paths(records):
    """{path: newest error time} from arr log records."""
    out = {}
    for r in records or []:
        m = _MEDIAINFO_RE.search((r or {}).get('message') or '')
        if m:
            p = m.group(1)
            t = r.get('time') or ''
            if t > out.get(p, ''):
                out[p] = t
    return out


def has_mediainfo(f):
    mi = (f or {}).get('mediaInfo') or {}
    return bool(mi.get('videoCodec'))


def _under(path, root):
    root = (root or '').rstrip('/')
    return bool(root) and (path == root or path.startswith(root + '/'))


class _Lookup:
    """One pass's view of the arr libraries, fetched only when a path needs it."""

    def __init__(self, io):
        self.io, self._owners = io, {}

    def _owner_list(self, who):
        if who not in self._owners:
            self._owners[who] = self.io.get(who, '/api/v3/series' if who == 'Sonarr' else '/api/v3/movie') or []
        return self._owners[who]

    def find(self, who, path):
        """The file's record as {'who','owner_id','file','title','episode_ids','monitored'}, or None if the
        arr no longer has a file at that path (it was replaced or removed)."""
        owners = [o for o in self._owner_list(who) if _under(path, o.get('path'))]
        if not owners:
            return None
        owner = max(owners, key=lambda o: len(o.get('path') or ''))
        oid = owner.get('id')
        if who == 'Sonarr':
            files = self.io.get(who, '/api/v3/episodefile', {'seriesId': oid}) or []
        else:
            files = self.io.get(who, '/api/v3/moviefile', {'movieId': oid}) or []
        f = next((x for x in files if x.get('path') == path), None)
        if f is None:
            return None
        rec = {'who': who, 'owner_id': oid, 'file': f, 'title': owner.get('title') or '?',
               'episode_ids': [], 'monitored': bool(owner.get('monitored'))}
        if who == 'Sonarr':
            eps = self.io.get(who, '/api/v3/episode', {'seriesId': oid, 'episodeFileId': f.get('id')}) or []
            eps = [e for e in eps if e.get('episodeFileId') == f.get('id')]
            rec['episode_ids'] = [e['id'] for e in eps if e.get('id') is not None]
            rec['monitored'] = rec['monitored'] and any(e.get('monitored') for e in eps)
            if eps:
                e = eps[0]
                rec['title'] += f" S{e.get('seasonNumber', 0):02d}E{e.get('episodeNumber', 0):02d}"
        return rec


def _source_hash(io, rec, path):
    """Deluge hash of the download the file was imported from, or None."""
    who, oid = rec['who'], rec['owner_id']
    try:
        if who == 'Sonarr':
            events = io.get(who, '/api/v3/history/series', {'seriesId': oid, 'eventType': 'downloadFolderImported'})
            events = [e for e in events or [] if e.get('episodeId') in rec['episode_ids']]
        else:
            events = io.get(who, '/api/v3/history/movie', {'movieId': oid, 'eventType': 'downloadFolderImported'}) or []
    except Exception:  # noqa: BLE001
        return None
    events = sorted((e for e in events if isinstance(e, dict)), key=lambda e: e.get('date') or '', reverse=True)
    exact = [e for e in events if ((e.get('data') or {}).get('importedPath') or '') == path]
    for e in exact or events:
        h = (e.get('downloadId') or '').lower()
        if h:
            return h
    return None


def _rescan(io, rec):
    if rec['who'] == 'Sonarr':
        io.post('Sonarr', '/api/v3/command', {'name': 'RescanSeries', 'seriesId': rec['owner_id']})
    else:
        io.post('Radarr', '/api/v3/command', {'name': 'RescanMovie', 'movieId': rec['owner_id']})


def _offload_state(io, path):
    """'yes' (an offloaded item: a library symlink into tierfs), 'no' (a regular file), or 'unknown' (the io
    raised or answered None: the mount or the path could not be read). Unknown is never taken for either
    answer: nothing is deleted, and a stored 'confirmed' or 'rescanned' state is left as it was.
    A promote in flight leaves the library symlink in place until it ends, so it reads as 'yes'."""
    fn = getattr(io, 'is_offloaded', None)
    if fn is None:
        return 'no'
    try:
        r = fn(path)
    except Exception:  # noqa: BLE001
        return 'unknown'
    return 'unknown' if r is None else ('yes' if r else 'no')


def _hold_offloaded(b, off):
    """Record a file that is, or may be, offloaded and so is left alone. 'yes' becomes the 'offloaded' state;
    'unknown' only adds a note and keeps whatever state the file had."""
    if off == 'yes':
        b.update(state='offloaded', note='offloaded file: left to tiering',
                 outcome='offloaded: left to tiering', would="nothing: offloaded files are tiering's")
    else:
        b.update(note='cannot tell whether it is offloaded; left alone',
                 outcome='unknown: left alone', would='nothing until the offload state can be read')


def _replace(io, rec):
    """Delete the broken file through the arr (its recycle bin applies) and search for a new copy."""
    fid = rec['file']['id']
    if rec['who'] == 'Sonarr':
        io.delete('Sonarr', f'/api/v3/episodefile/{fid}')
        io.post('Sonarr', '/api/v3/command', {'name': 'EpisodeSearch', 'episodeIds': rec['episode_ids']})
    else:
        io.delete('Radarr', f'/api/v3/moviefile/{fid}')
        io.post('Radarr', '/api/v3/command', {'name': 'MoviesSearch', 'movieIds': [rec['owner_id']]})


def broken_files_pass(io, state, now, apply=False):
    """One pass over the arrs' media-info errors. Returns the report rows (also kept in state)."""
    broken = state.setdefault('broken', {})
    fine = state.setdefault('fine', {})   # path -> newest error already dealt with (readable, replaced or gone)
    lookup = _Lookup(io)
    seen_paths = set()
    for who in io.services:
        try:
            recs = (io.get(who, '/api/v3/log', {'page': 1, 'pageSize': LOG_PAGE_SIZE, 'sortKey': 'time',
                                                'sortDirection': 'descending', 'level': 'error'}) or {}).get('records')
        except Exception as e:  # noqa: BLE001
            io.log(f'[arr-health] {who} log read failed ({type(e).__name__}); its files wait for the next pass')
            seen_paths.update(p for p, b in broken.items() if b.get('who') == who)
            continue
        # A broken file (moov atom not found, ...) is the media's fault, not this code's: only a message that
        # says it could not parse media info but no longer matches _MEDIAINFO_RE is a parse fault of ours.
        _note_mediainfo_drift(recs, state)
        for path, err_time in mediainfo_error_paths(recs).items():
            seen_paths.add(path)
            if path not in broken and fine.get(path) == err_time:
                continue   # already found readable after this error; no new error since
            if path not in broken:
                broken[path] = {'who': who, 'first_error': err_time, 'state': 'new'}
            broken[path]['last_error'] = err_time
    state['fine'] = fine = {p: t for p, t in fine.items() if p in seen_paths}
    # Entries no longer in either log and never confirmed are dropped; confirmed ones are kept until fixed.
    for path in [p for p, b in broken.items() if p not in seen_paths and b['state'] in ('new', 'copying', 'offloaded')]:
        broken.pop(path)

    actionable = []
    offloaded_n = 0   # files this pass that are confirmed offloaded and unreadable: a mount-wide outage looks like this
    for path, b in list(broken.items()):
        try:
            rec = lookup.find(b['who'], path)
        except Exception as e:  # noqa: BLE001
            b['note'] = f'lookup failed ({type(e).__name__}); retry next pass'
            continue
        if rec is None:
            if b['state'] not in ('new', 'copying', 'offloaded'):
                io.record('arr-health', f'Broken file gone from {b["who"]} (replaced or removed): {path}')
            if b.get('last_error'):
                fine[path] = b['last_error']
            broken.pop(path)
            continue
        b['title'] = rec['title']
        if has_mediainfo(rec['file']):
            if b['state'] not in ('new', 'copying'):
                io.record('arr-health', f'{rec["title"]}: file reads fine again after {b["state"]}')
            if b.get('last_error'):
                fine[path] = b['last_error']
            broken.pop(path)
            continue
        off = _offload_state(io, path)
        if off == 'no' and b['state'] == 'offloaded':
            # Promoted or restored: the file is a real file again. Its earlier rescan (if any) is stale,
            # so start over: rescan first, then confirm, before anything is deleted.
            b.update(state='new')
            b.pop('since', None)
            b.pop('outcome', None)
            b.pop('would', None)
            b['note'] = 'no longer offloaded; rescanning'
        if off != 'no':
            # An offloaded file is a symlink into tierfs: a failed probe there is a tierfs/usenet
            # problem, not a bad file, and the arr's delete would remove the only local pointer
            # (the library symlink). Tiering owns it; never rescan-delete-search.
            if off == 'yes':
                offloaded_n += 1   # only confirmed answers: an unknown one (outside the mount root) is no outage sign
            _hold_offloaded(b, off)
            continue
        mtime = io.file_mtime(path)
        if mtime is not None and now - mtime < COPY_GRACE:
            b.update(state='copying', note='modified in the last hour; may still be copying')
            continue
        if b['state'] in ('new', 'copying'):
            try:
                _rescan(io, rec)
                b['note'] = f'rescan asked of {rec["who"]}; confirm on a later pass'
            except Exception as e:  # noqa: BLE001
                b['note'] = f'rescan failed ({type(e).__name__})'
            b.update(state='rescanned', since=now)
            continue
        if now - b.get('since', now) < CONFIRM_GAP:
            continue
        if b['state'] == 'rescanned':
            b['state'] = 'confirmed'
            io.record('arr-health', f'Broken file confirmed in {rec["who"]}: {rec["title"]} ({path.rsplit("/", 1)[-1]})')
        actionable.append((path, b, rec))

    mass = len(actionable) > MASS_LIMIT
    if mass and not state.get('mass_alerted'):
        io.push('Many broken files at once', f'{len(actionable)} library files have no media info. That looks like '
                f'a mount or ffprobe problem, so nothing was changed. See /digest.')
        io.record('arr-health', f'{len(actionable)} broken files at once; changed nothing')
    state['mass_alerted'] = mass

    # Offloaded files do not count toward `mass`, yet many of them unreadable at once is the one sign of a
    # mount-wide outage (tierfs or the library mount): say so once, and replace nothing meanwhile.
    mount_down = offloaded_n > MASS_LIMIT
    if mount_down and not state.get('mount_alerted'):
        io.push('Library mount may be down', f'{offloaded_n} offloaded library files have no media info at once. '
                f'That looks like the tierfs mount is down, so nothing was changed. See /digest.')
        io.record('arr-health', f'{offloaded_n} offloaded files unreadable at once; changed nothing')
    state['mount_alerted'] = mount_down

    replaced = 0
    for path, b, rec in actionable:
        h = None if b.get('rechecked') else _source_hash(io, rec, path)
        in_deluge = False
        if h:
            try:
                in_deluge = bool(io.deluge_has(h))
            except Exception:  # noqa: BLE001
                in_deluge = False
        if in_deluge:
            b['would'] = 'recheck the source torrent in Deluge'
        elif not rec['monitored']:
            b['would'] = 'nothing: not monitored, so no search would follow a delete'
        else:
            b['would'] = f'delete the file in {rec["who"]} and search for a new copy'
        if not apply or mass or mount_down:
            b['outcome'] = ('held: too many at once' if mass else
                            'held: the mount may be down' if mount_down else 'dry run')
            continue
        if not rec['monitored'] and not in_deluge:
            b['outcome'] = 'left alone (not monitored)'
            continue
        if getattr(io, 'busy', None) is not None and io.busy(path):
            b['outcome'] = 'waiting: someone is playing it'
            continue
        # busy() may have waited while the file was offloaded: ask again right before the recheck or the delete
        off = _offload_state(io, path)
        if off != 'no':
            _hold_offloaded(b, off)
            b['outcome'] = 'waiting: it was offloaded meanwhile' if off == 'yes' else b['outcome']
            continue
        try:
            if in_deluge:
                io.deluge_recheck(h)
                b.update(rechecked=True, state='rechecked', since=now, outcome='rechecked torrent')
                io.record('arr-health', f'{rec["title"]}: broken file, rechecking its torrent in Deluge')
            elif replaced >= MAX_REPLACE_PER_PASS:
                b['outcome'] = f'waiting: {MAX_REPLACE_PER_PASS} per pass'
            else:
                _replace(io, rec)
                replaced += 1
                if b.get('last_error'):
                    fine[path] = b['last_error']
                broken.pop(path)
                io.record('arr-health', f'{rec["title"]}: deleted broken file {path.rsplit("/", 1)[-1]} and searched')
        except Exception as e:  # noqa: BLE001
            b['outcome'] = f'error: {type(e).__name__}'
    state['broken_pass'] = {'ts': now, 'apply': bool(apply), 'mass': mass}
    return [dict(b, path=p) for p, b in broken.items()]


# ── 4. stuck imports ──────────────────────────────────────────────────────────

def _added_ts(v):
    """Epoch seconds from an arr ISO time like 2026-11-15T10:00:00.1234567Z (UTC), or None."""
    m = re.match(r'(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)', v or '')
    if not m:
        return None
    return calendar.timegm(tuple(int(x) for x in m.groups()) + (0, 0, 0))


def _is_stuck_pending(r, now):
    if not isinstance(r, dict) or r.get('trackedDownloadState') != 'importPending':
        return False
    texts = []
    for sm in r.get('statusMessages') or []:
        if isinstance(sm, dict):
            texts.append(str(sm.get('title') or ''))
            texts.extend(str(m) for m in sm.get('messages') or [])
    blob = ' '.join(texts).lower()
    if not any(n in blob for n in _NOT_UPGRADE):
        return False
    added = _added_ts(r.get('added'))
    return added is not None and now - added > STUCK_PENDING_HOURS * 3600


def stuck_pending_pass(io, state, now, apply=False):
    """Queue items waiting to import as 'not an upgrade' for over STUCK_PENDING_HOURS. With apply they are
    removed from the arr queue and blocklisted; the torrent stays in the download client. Returns report rows."""
    rows, removed = [], 0
    for who in io.services:
        unknown = 'includeUnknownSeriesItems' if who == 'Sonarr' else 'includeUnknownMovieItems'
        try:
            q = io.get(who, '/api/v3/queue', {'pageSize': 200, unknown: 'false'})
        except Exception as e:  # noqa: BLE001
            io.log(f'[arr-health] {who} queue read failed ({type(e).__name__})')
            continue
        recs = q.get('records') if isinstance(q, dict) else q
        done = 0
        for r in recs or []:
            if not _is_stuck_pending(r, now):
                continue
            row = {'who': who, 'id': r.get('id'), 'title': r.get('title') or '?',
                   'age_h': int((now - _added_ts(r.get('added'))) // 3600),
                   'would': 'remove from the queue and blocklist, keep the torrent'}
            rows.append(row)
            if not apply:
                row['outcome'] = 'dry run'
                continue
            if removed >= MAX_REPLACE_PER_PASS:
                row['outcome'] = f'waiting: {MAX_REPLACE_PER_PASS} per pass'
                continue
            try:
                io.delete(who, f'/api/v3/queue/{r.get("id")}?removeFromClient=false&blocklist=true')
                removed += 1
                done += 1
                row['outcome'] = 'removed, torrent kept'
            except Exception as e:  # noqa: BLE001
                row['outcome'] = f'error: {type(e).__name__}'
        if done:
            io.record('arr-health', f'{who}: {done} stuck import{"s" if done != 1 else ""} '
                      f'(not an upgrade, {STUCK_PENDING_HOURS}h+) removed from the queue, torrent kept')
    state['stuck'] = rows
    state['stuck_pass'] = {'ts': now, 'apply': bool(apply)}
    return rows


# ── /digest ───────────────────────────────────────────────────────────────────

def digest_html(state, fmt_ts=str):
    esc = lambda v: str('' if v is None else v).replace('&', '&amp;').replace('<', '&lt;')  # noqa: E731
    parts = []
    outs = state.get('outages') or {}
    if outs:
        rows = ''.join(f"<tr><td>{esc(_label(k))}</td><td>{esc(fmt_ts(o.get('since')))}</td>"
                       f"<td>{'pushed' if o.get('alerted') else 'watching'}</td><td>{esc(o.get('message'))}</td></tr>"
                       for k, o in sorted(outs.items()))
        parts.append(f"<h2>Down right now: {len(outs)}</h2><table>{rows}</table>")
    bp = state.get('broken_pass')
    broken = state.get('broken') or {}
    if bp:
        head = ('apply' if bp.get('apply') else 'dry run, nothing changed') + f" - last pass {esc(fmt_ts(bp.get('ts')))}"
        rows = ''.join(
            f"<tr><td>{esc(b.get('who'))}</td><td>{esc(b.get('title') or p.rsplit('/', 1)[-1])}</td>"
            f"<td>{esc(b.get('state'))}</td><td>{esc(b.get('outcome') or b.get('note') or '')}</td>"
            f"<td>{esc(b.get('would') or '')}</td></tr>" for p, b in sorted(broken.items()))
        parts.append(f"<h2>Broken library files: {len(broken)}</h2><div class='sub'>{head}</div>"
                     f"<table><tr><td><b>arr</b></td><td><b>item</b></td><td><b>state</b></td><td><b>result</b></td>"
                     f"<td><b>apply would</b></td></tr>{rows or '<tr><td>none</td></tr>'}</table>")
    sp = state.get('stuck_pass')
    stuck = state.get('stuck') or []
    if sp:
        head = ('apply' if sp.get('apply') else 'dry run, nothing changed') + f" - last pass {esc(fmt_ts(sp.get('ts')))}"
        rows = ''.join(
            f"<tr><td>{esc(r.get('who'))}</td><td>{esc(r.get('title'))}</td><td>{esc(r.get('age_h'))}h</td>"
            f"<td>{esc(r.get('outcome') or '')}</td><td>{esc(r.get('would') or '')}</td></tr>" for r in stuck)
        parts.append(f"<h2>Stuck imports (not an upgrade): {len(stuck)}</h2><div class='sub'>{head}</div>"
                     f"<table><tr><td><b>arr</b></td><td><b>item</b></td><td><b>age</b></td><td><b>result</b></td>"
                     f"<td><b>apply would</b></td></tr>{rows or '<tr><td>none</td></tr>'}</table>")
    return ''.join(parts)
