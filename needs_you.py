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
PUSH_GAP_S = 1800   # at most one push in this long; items that arrive meanwhile go out as one push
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
    d.setdefault('push', {})
    return d


def _save(path, d):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or '.', prefix='.needs-you-')
    with os.fdopen(fd, 'w') as f:
        json.dump(d, f)
    os.replace(tmp, path)


def _flush(d, now, waiting=()):
    """The push text now due (or None); updates the push state.  Held items wait for the next call."""
    p = d['push']
    w = p['waiting'] = p.get('waiting', []) + list(waiting)
    if not w or now - p.get('last', 0) < PUSH_GAP_S:
        return None
    p['waiting'], p['last'] = [], now
    what = list(dict.fromkeys(w))
    return f'Needs you: {what[0]}.' if len(w) == 1 else f'{len(w)} things need you: {"; ".join(what)}.'


def _send(push, msg, url):
    if msg:
        try:
            push('Plex needs you', msg, url or None)
        except Exception:  # noqa: BLE001  # the page still has it
            pass


def note(path, body, now, push, url=''):
    """An alert body with a ``needs_you`` dict: open, count again, or close an item."""
    ny = body['needs_you']
    key = str(ny.get('key') or '')[:80]
    if not key:
        return
    with LOCK:
        d = _load(path)
        items, it = d['items'], d['items'].get(key)
        for k in [k for k, v in items.items() if v['state'] == 'done' and now - v.get('ended', now) > KEEP_S]:
            del items[k]
        if ny.get('close'):
            if it and it['state'] in LIVE:
                it.update(state='done', outcome=str(ny.get('outcome') or 'It cleared by itself.')[:300], ended=now)
                _save(path, d)
            return
        acts = [a for a in ny.get('actions') or [] if a in LABELS and a != 'leave'] + ['leave']
        fresh = {'title': str(ny.get('title') or '')[:200], 'text': str(ny.get('text') or '')[:600], 'actions': acts}
        kind = str(body.get('kind') or '')
        if it and it['state'] in LIVE:
            it.update(fresh, count=it['count'] + 1)
            msg = _flush(d, now)
        else:
            items[key] = {**fresh, 'first': now, 'count': 1, 'state': 'open', 'outcome': ''}
            msg = _flush(d, now, [WHAT.get(kind, 'something needs a look')])
        _save(path, d)
    _send(push, msg, url)


def flush(path, now, push, url=''):
    """Held pushes whose wait is over (the runner's minute poll calls this)."""
    with LOCK:
        d = _load(path)
        msg = _flush(d, now)
        if msg:
            _save(path, d)
    _send(push, msg, url)


def decide(path, key, action, now):
    """True when the tap matches an open item and one of its own actions."""
    with LOCK:
        d = _load(path)
        it = d['items'].get(key) if isinstance(key, str) else None
        if not it or it['state'] not in ('open', 'failed') or not isinstance(action, str) or action not in it['actions']:
            return False
        if action == 'leave':
            it.update(state='done', outcome='Left as it is.', ended=now)
        else:
            d['seq'] = d.get('seq', 0) + 1  # one counter for every item: a reopened item never repeats a number
            it.update(state='decided', action=action, seq=d['seq'], outcome='')
        _save(path, d)
        return True


def decisions(path):
    return [{'key': k, 'action': v['action'], 'seq': v['seq']} for k, v in _load(path)['items'].items()
            if v['state'] == 'decided']


def result(path, key, seq, ok, text, now, push, url=''):
    with LOCK:
        d = _load(path)
        it = d['items'].get(key)
        if not it or it['state'] != 'decided' or it.get('seq') != seq:
            return False
        it.update(state='done' if ok else 'failed', outcome=str(text)[:300], ended=now)
        msg = None if ok else _flush(d, now, [WHAT['decision_failed']])  # the one second push an item gets
        _save(path, d)
    _send(push, msg, url)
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
