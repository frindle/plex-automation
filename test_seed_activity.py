"""seed_activity: sample spacing and pruning, deltas, verdicts, tracker class, label allowlisting, no names or hosts
in the report, corrupt state. All data is made up."""
import json
import os
import stat

import seed_activity as sa

DAY = 86400
GB = 1024 ** 3
NOW = 1_000_000_000
CFG = sa.make_cfg(21, 14, env={})


def tor(**kw):
    t = {'total_uploaded': 10 * GB, 'seeding_time': 30 * DAY, 'time_since_upload': 30 * DAY, 'is_finished': True,
         'progress': 100.0, 'label': 'radarr', 'tracker_host': 'tracker.example.org', 'ratio': 1.5, 'state': 'Seeding'}
    t.update(kw)
    return t


# ── snapshot ─────────────────────────────────────────────────────────────────

def test_seed_floor_covers_tracker_hnr_minimum():
    aw = __import__('arr-webhook')
    assert aw.TL_HNR_DAYS == 14 and aw.SEED_DAYS >= aw.TL_HNR_DAYS


def test_first_sample_recorded():
    st = sa.snapshot({'hashes': {}}, {'h1': tor(total_uploaded=5)}, NOW)
    assert st['hashes']['h1']['s'] == [[NOW, 5]]


def test_min_gap_spacing():
    st = sa.snapshot({'hashes': {}}, {'h1': tor(total_uploaded=5)}, NOW)
    st = sa.snapshot(st, {'h1': tor(total_uploaded=6)}, NOW + 6 * 3600)
    assert st['hashes']['h1']['s'] == [[NOW, 5]]
    st = sa.snapshot(st, {'h1': tor(total_uploaded=7)}, NOW + 72000)
    assert st['hashes']['h1']['s'] == [[NOW, 5], [NOW + 72000, 7]]


def test_prune_keeps_window_anchor():
    samples = [[NOW - d * DAY, 100 - d] for d in (60, 50, 46, 44, 10)]
    st = sa.snapshot({'hashes': {'h1': {'s': samples}}}, {'h1': tor(total_uploaded=200)}, NOW)
    kept = [s[0] for s in st['hashes']['h1']['s']]
    # 60d and 50d are gone; 46d is the newest at or before the 45d window start and stays as the anchor
    assert kept == [NOW - 46 * DAY, NOW - 44 * DAY, NOW - 10 * DAY, NOW]


def test_absent_hash_dropped_once_old():
    old = {'hashes': {'gone': {'s': [[NOW - 50 * DAY, 1]]}, 'recent': {'s': [[NOW - 5 * DAY, 1]]}}}
    st = sa.snapshot(old, {}, NOW)
    assert 'gone' not in st['hashes'] and 'recent' in st['hashes']


def test_re_add_restarts_history():
    st = {'hashes': {'h1': {'s': [[NOW - 5 * DAY, 900], [NOW - 3 * DAY, 1000]]}}}
    st = sa.snapshot(st, {'h1': tor(total_uploaded=10)}, NOW)
    assert st['hashes']['h1']['s'] == [[NOW, 10]]


def test_missing_total_adds_nothing():
    t = tor()
    del t['total_uploaded']
    st = sa.snapshot({'hashes': {}}, {'h1': t}, NOW)
    assert st['hashes']['h1']['s'] == []


# ── deltas ───────────────────────────────────────────────────────────────────

def test_uploaded_since_full_history():
    s = [[NOW - 40 * DAY, 100], [NOW - 8 * DAY, 400], [NOW - 6 * DAY, 500]]
    assert sa.uploaded_since(s, NOW, 7, 900) == (500, False)   # anchored at the 8d-old sample
    assert sa.uploaded_since(s, NOW, 30, 900) == (500 + 300, False)


def test_uploaded_since_partial_uses_oldest():
    s = [[NOW - 3 * DAY, 400]]
    assert sa.uploaded_since(s, NOW, 7, 900) == (500, True)


def test_uploaded_since_no_history_or_total():
    assert sa.uploaded_since([], NOW, 7, 900) == (0, True)
    assert sa.uploaded_since([[NOW, 1]], NOW, 7, None) == (0, True)


# ── verdicts ─────────────────────────────────────────────────────────────────

def v(t, cfg=CFG):
    return sa.classify(t, [], NOW, cfg)[0]


def test_every_verdict():
    assert v(tor(label='adult')) == 'keep-label'
    assert v(tor(label='ADULT')) == 'keep-label'
    assert v(tor(is_finished=False)) == 'unfinished'
    assert v(tor(progress=60.0)) == 'unfinished'
    assert v(tor(seeding_time=2 * DAY)) == 'seed-floor'
    assert v(tor(seeding_time=17 * DAY)) == 'review'
    assert v(tor(seeding_time=None)) == 'seed-floor'
    assert v(tor(time_since_upload=2 * DAY)) == 'active'
    assert v(tor(time_since_upload=0)) == 'active'
    assert v(tor(time_since_upload=None)) == 'unknown'
    assert v(tor(time_since_upload=20 * DAY)) == 'safe'
    assert v(tor(time_since_upload=-1, total_uploaded=0)) == 'safe'
    assert v(tor(time_since_upload=-1)) == 'unknown'          # -1 with bytes uploaded is not 'never'


def test_review_window():
    # idle torrents so only the age decides
    assert v(tor(seeding_time=13 * DAY, time_since_upload=40 * DAY)) == 'seed-floor'
    assert v(tor(seeding_time=14 * DAY, time_since_upload=40 * DAY)) == 'review'
    r = sa.classify(tor(seeding_time=15 * DAY, time_since_upload=40 * DAY), [], NOW, CFG)
    assert r[0] == 'review' and 'tracker minimum' in r[1] and '21d' in r[1]
    assert v(tor(seeding_time=15 * DAY, time_since_upload=DAY)) == 'review'
    assert v(tor(seeding_time=21 * DAY - 1, time_since_upload=-1)) == 'review'
    assert v(tor(seeding_time=22 * DAY, time_since_upload=40 * DAY)) == 'safe'
    assert v(tor(seeding_time=22 * DAY, time_since_upload=DAY)) == 'active'


def test_review_rows_in_report():
    rep = sa.report({'hashes': {}}, {'aa': tor(seeding_time=15 * DAY)}, NOW, CFG)
    assert rep['counts']['review'] == 1 and rep['rows'][0]['verdict'] == 'review'


def test_verdict_order():
    assert v(tor(label='adult', is_finished=False)) == 'keep-label'
    assert v(tor(is_finished=False, seeding_time=1)) == 'unfinished'
    assert v(tor(seeding_time=1, time_since_upload=1)) == 'seed-floor'


def test_active_boundary_and_off():
    assert v(tor(time_since_upload=14 * DAY - 1)) == 'active'
    assert v(tor(time_since_upload=14 * DAY)) == 'safe'
    off = sa.make_cfg(21, 0, env={})
    assert v(tor(time_since_upload=DAY), off) == 'safe'


def test_keep_labels_env():
    cfg = sa.make_cfg(21, 14, env={'SEED_ACTIVITY_KEEP_LABELS': 'vip'})
    assert v(tor(label='adult'), cfg) == 'keep-label'      # the env list adds, never replaces
    assert v(tor(label='vip'), cfg) == 'keep-label'
    assert v(tor(label='radarr'), cfg) == 'safe'


def test_tracker_class():
    assert sa.tracker_class(tor(tracker_host='tracker.torrentleech.org'), CFG) == 'tl'
    assert sa.tracker_class(tor(tracker_host='Tleech.example'), CFG) == 'tl'
    assert sa.tracker_class(tor(tracker_host='other.example'), CFG) == 'other'
    assert sa.tracker_class(tor(tracker_host=None), CFG) == 'other'
    cfg = sa.make_cfg(21, 14, env={'SEED_ACTIVITY_TL_MATCH': 'priv'})
    assert sa.tracker_class(tor(tracker_host='a.priv.example'), cfg) == 'tl'


def test_label_allowlist():
    assert sa.log_label('Radarr') == 'radarr'
    assert sa.log_label('adult') == 'adult'
    assert sa.log_label('some-private-name') == '<other>'
    assert sa.log_label(None) == '<other>'


# ── report ───────────────────────────────────────────────────────────────────

def test_report_counts_and_rows_have_no_names_hosts():
    torrents = {
        'aa': tor(tracker_host='tracker.torrentleech.org', time_since_upload=DAY, name='Secret.Movie.2020',
                  save_path='/data/secret/path', label='radarr'),
        'bb': tor(label='my-private-label', time_since_upload=-1, total_uploaded=0),
        'cc': tor(label='adult'),
    }
    state = {'hashes': {'aa': {'s': [[NOW - 8 * DAY, 4 * GB]]}}}
    rep = sa.report(state, torrents, NOW, CFG)
    assert rep['counts']['active'] == 1 and rep['counts']['safe'] == 1 and rep['counts']['keep-label'] == 1
    assert rep['by_tracker']['active'] == {'tl': 1, 'other': 0}
    assert rep['by_label'] == {'radarr': 1, '<other>': 1, 'adult': 1}
    assert rep['uploaded_gb']['d7'] == 6.0
    # the monitor's oldest sample (8d) reaches back 7d but not 30d; only torrents without an anchor count as partial
    assert rep['uploaded_gb']['d7_partial'] is False and rep['uploaded_gb']['d30_partial'] is True
    assert rep['uploaded_gb']['d7_partial_count'] == 2
    text = json.dumps(rep) + sa.summary_line(rep)
    for secret in ('Secret.Movie', '/data/secret', 'torrentleech', 'tracker.example', 'my-private-label'):
        assert secret not in text, secret
    row = next(r for r in rep['rows'] if r['hash'] == 'aa')
    assert set(row) == {'hash', 'label', 'tracker', 'verdict', 'reason', 'seeded_days', 'days_since_upload',
                        'uploaded_gb_7d', 'uploaded_gb_30d'}
    assert row['tracker'] == 'tl' and row['days_since_upload'] == 1.0 and row['seeded_days'] == 30.0
    never = next(r for r in rep['rows'] if r['hash'] == 'bb')
    assert never['days_since_upload'] is None
    assert 'rows' not in sa.counts_only(rep) and 'rows' in sa.counts_only(rep, True)


# ── state files ──────────────────────────────────────────────────────────────

def test_save_state_atomic_mode_600(tmp_path):
    p = str(tmp_path / 's.json')
    sa.save_state(p, {'hashes': {'h': {'s': [[1, 2]]}}})
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert not os.path.exists(p + '.tmp')
    assert sa.load_state(p) == {'hashes': {'h': {'s': [[1, 2]]}}}


def test_missing_and_corrupt_state(tmp_path, caplog):
    assert sa.load_state(str(tmp_path / 'nope.json')) == {'hashes': {}}
    bad = tmp_path / 'bad.json'
    bad.write_text('{"hashes": SECRETCONTENT')
    with caplog.at_level('WARNING'):
        assert sa.load_state(str(bad)) == {'hashes': {}}
    assert caplog.messages and 'SECRETCONTENT' not in ' '.join(caplog.messages)
    odd = tmp_path / 'odd.json'
    odd.write_text('[1, 2]')
    assert sa.load_state(str(odd)) == {'hashes': {}}
