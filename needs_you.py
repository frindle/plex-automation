"""Things that need a person: one small JSON file, a push for each new one, and the page's decisions.

The tiering runner opens an item (an alert with ``needs_you`` in its body) only where its code has stopped trying,
and closes it when the thing is solved.  Ordinary alerts never come here and never push.  A decision is only
``{key, action}``: both must match an open item and its own action list; the runner checks them again against
its own fixed list and the row's present state.  Everything the page shows is HTML-escaped.
"""
import json
import os
import tempfile
import threading
import time
from html import escape

LOCK = threading.Lock()
START = time.time()
PUSH_GAP_S = 1800   # at most one push in this long; items that arrive meanwhile go out as one push
SILENT_S = 3600     # the runner polls once a minute; quiet for this long it is dead or hangs
KEEP_S = 14 * 86400  # a finished item stays on the page this long
LIVE = ('open', 'decided', 'failed')

LABELS = {  # action -> (button, what it does)
    'retry': ('Try again', 'Clears the waiting time, so the automation tries this file again on its next pass.'),
    'restore': ('Restore the file', 'Brings the file back onto the library disk from its cloud copy.'),
    'undo_swap': ('Undo the swap', 'Puts the old file back where the swap replaced it, if it is still kept.'),
    'leave': ('Leave it', 'Closes this item and changes nothing.'),
}
CONFIRM = ('restore', 'undo_swap')  # a second tap on the page
WHAT = {  # the push says only this: no title, path, host or id goes to a third party
    'promote_gave_up': 'a file will not come back to the library disk',
    'demote_gave_up': 'a file will not move off the library disk',
    'swap_stuck': 'a file swap is stuck',
    'tierfs_mount_dead': 'the file mount is down',
    'history_shrunk': "Plex's play history shrank",
    'runner_crash_loop': 'the tiering runner keeps crashing',
    'mass_loss': 'many files are lost at once',
    'first_minutes_mass': 'many offloaded files lack their first minutes',
    'l_gone_mass': 'many library files are missing at once',
    'l_superseded_mass': 'many library files are missing at once',
    'weekly_failed': 'the nightly file check has not worked for days',
    'provider_silent': 'a Usenet account does not work',
    'redownload_stalled': 'a lost file could not be downloaded again',
    'lost_no_way_back': 'a lost file has no way back',
    'lost_recover_blocked': 'a lost file cannot be put back in its place',
    'lost_file': 'a file is lost',
    'l_shuffle': 'a library file is not where it should be',
    'arr_detached_stuck': 'a library file is not where it should be',
    'local_file_damaged': 'a library file is damaged',
    'runner_silent': 'the automation has stopped',
    'decision_failed': 'a fix did not work',
}


def _load(path):
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    d = d if isinstance(d, dict) else {}
    d.setdefault('items', {})
    return d


def _save(path, d):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or '.', prefix='.needs-you-')
    with os.fdopen(fd, 'w') as f:
        json.dump(d, f)
    os.replace(tmp, path)


def _close(d, key, text, now):
    it = d['items'].get(key) or {}
    it.pop('left', None)
    if it.get('state') in LIVE:
        it.update(state='done', outcome=text[:300], ended=now)


def note(path, body, now):
    """An alert body with a ``needs_you`` dict: open, count again, or close an item.  `tick` pushes it."""
    ny = body['needs_you']
    key = str(ny.get('key') or '')[:80]
    if not key:
        return
    with LOCK:
        d = _load(path)
        items = d['items']
        for k in [k for k, v in items.items() if v['state'] == 'done' and now - v.get('ended', now) > KEEP_S]:
            del items[k]
        it = items.get(key)
        if ny.get('close'):
            _close(d, key, str(ny.get('outcome') or 'It cleared by itself.'), now)
        elif not (it and it.get('left')):  # the person said "leave it": quiet until it is solved once
            acts = [a for a in ny.get('actions') or [] if a in LABELS and a != 'leave'] + ['leave']
            fresh = {'title': str(ny.get('title') or '')[:200], 'text': str(ny.get('text') or '')[:600], 'actions': acts}
            if it and it['state'] in LIVE:
                it.update(fresh, count=it['count'] + 1)
            else:
                items[key] = {**fresh, 'first': now, 'count': 1, 'state': 'open', 'outcome': '',
                              'tell': WHAT.get(str(body.get('kind') or ''), 'something needs a look')}
        _save(path, d)


def tick(path, now, push, url=''):
    """Once a minute, in the app's own thread: one push for every open item nobody was told of, at most one in
    PUSH_GAP_S (one the push service did not take is tried again), and an item when the runner went quiet: a dead
    or hanging runner cannot raise one itself."""
    d = _load(path)
    if d.get('polled') and now - max(d['polled'], START) >= SILENT_S and 'runner_silent' not in _open(d):
        note(path, {'kind': 'runner_silent', 'needs_you': {
            'key': 'runner_silent', 'title': 'The tiering automation has stopped',
            'text': 'Nothing has been heard from it for an hour. Files on the library disk play; files that are only in '
                    'the cloud may not. Restart the plex tiering container.'}}, now)
    with LOCK:
        d = _load(path)
        due = {k: v['tell'] for k, v in d['items'].items() if v.get('tell') and v['state'] in ('open', 'failed')}
        if not due or now - d.get('pushed', 0) < PUSH_GAP_S:
            return
        d['pushed'] = now
        _save(path, d)
    what = '; '.join(dict.fromkeys(due.values()))
    if push('Plex needs you', f'{len(due)} things need you: {what}.' if len(due) > 1 else f'Needs you: {what}.', url or None):
        with LOCK:
            d = _load(path)
            for k, told in due.items():
                if (d['items'].get(k) or {}).get('tell') == told:
                    del d['items'][k]['tell']
            _save(path, d)


def decide(path, key, action, now):
    """True when the tap matches an open item and one of its own actions."""
    with LOCK:
        d = _load(path)
        it = d['items'].get(key) if isinstance(key, str) else None
        if not it or it['state'] not in ('open', 'failed') or not isinstance(action, str) or action not in it['actions']:
            return False
        if action == 'leave':
            it.update(state='done', outcome='Left as it is.', ended=now, left=True)
        else:
            # one rising number for every item, never repeated, also when this file was lost: the runner runs each once
            d['seq'] = max(d.get('seq', 0) + 1, int(now))
            it.update(state='decided', action=action, seq=d['seq'], outcome='')
        _save(path, d)
        return True


def _open(d):
    return [k for k, v in d['items'].items() if v['state'] in LIVE or v.get('left')]


def poll(path, now):
    """The runner's minute poll: what was decided, and the keys it still has to close (it may have restarted)."""
    with LOCK:
        d = _load(path)
        d['polled'] = now
        _close(d, 'runner_silent', 'It runs again.', now)
        _save(path, d)
    return {'open': _open(d), 'decisions': [{'key': k, 'action': v['action'], 'seq': v['seq']}
                                            for k, v in d['items'].items() if v['state'] == 'decided']}


def result(path, key, seq, ok, text, now):
    with LOCK:
        d = _load(path)
        it = d['items'].get(key) if isinstance(key, str) else None
        if not it or it['state'] != 'decided' or it.get('seq') != seq:
            return False
        it.update(state='done' if ok else 'failed', outcome=str(text)[:300], ended=now)
        if not ok:
            it['tell'] = WHAT['decision_failed']  # the one second push an item gets
        _save(path, d)
    return True


def _when(ts):
    return time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(ts))


def _card(key, it):
    state, h = it['state'], escape
    out = [f"<div class='card {state}'><h2>{h(it['title'])}</h2><p>{h(it['text'])}</p>",
           f"<p class='sub'>First seen {_when(it['first'])} &middot; seen {it['count']} time(s)</p>"]
    if state == 'decided':
        out.append(f"<p class='st'>Waiting for the automation to do: {h(LABELS[it['action']][0])}. This page updates itself.</p>")
    elif state == 'failed':
        out.append(f"<p class='st bad'>That did not work: {h(it['outcome'])}</p>")
    elif state == 'done':
        out.append(f"<p class='st ok'>Done: {h(it['outcome'])}</p>")
    if state in ('open', 'failed'):
        for a in it['actions']:
            label, what = LABELS[a]
            out.append(f"<p><button data-k='{h(key)}' data-a='{a}'{' data-c=1' if a in CONFIRM else ''}>{h(label)}</button> "
                       f"<span class='sub'>{h(what)}</span></p>")
    return ''.join(out) + '</div>'


def page(path):
    items = sorted(_load(path)['items'].items(), key=lambda kv: (kv[1]['state'] == 'done', -kv[1]['first']))
    live = any(v['state'] == 'decided' for _, v in items)
    cards = ''.join(_card(k, v) for k, v in items) or "<p class='sub'>Nothing needs you.</p>"
    return f'''<!doctype html><html><head><title>plex-automation needs you</title>
<meta name="viewport" content="width=device-width, initial-scale=1">{'<meta http-equiv="refresh" content="20">' if live else ''}
<style>
body {{ background:#0e1216; color:#cdd6e0; font: 17px/1.5 -apple-system, sans-serif; margin: 1rem auto; max-width: 700px; padding: 0 1rem; }}
h1 {{ font-size: 1.4rem; }} h2 {{ font-size: 1.15rem; margin: 0 0 .4rem; }} .sub {{ color:#7a8794; font-size: 14px; }}
.card {{ background:#161d25; border-radius: 10px; padding: 1rem; margin-bottom: 1rem; }} .card.done {{ opacity: .6; }}
.st {{ font-weight: 600; }} .bad {{ color:#ff6b6b; }} .ok {{ color:#a9dc76; }}
button {{ background:#2563eb; color:#fff; border:0; border-radius: 8px; padding: 14px 20px; font-size: 17px; width: 100%; max-width: 20rem; }}
button[data-armed] {{ background:#dc2626; }}
</style></head><body><h1>Needs you</h1>{cards}
<script>
document.querySelectorAll('button[data-a]').forEach(function (b) {{ b.onclick = async function () {{
  if (b.dataset.c && !b.dataset.armed) {{ b.dataset.armed = 1; b.textContent = 'Tap again to confirm'; return; }}
  b.disabled = true;
  await fetch('/needs-you/decide', {{method: 'POST', headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{key: b.dataset.k, action: b.dataset.a}})}});
  location.reload();
}}; }});
</script></body></html>'''
