"""An HEVC (or AV1) upgrade that is noticeably smaller than the x264 file it replaces, at the same or a lower
resolution and source tier, is not an upgrade (2026-11/12: about 150 episodes swapped for x265 rips a quarter of the
size, which then buffered behind the leftover bigger version). HEVC needs about half the bits, so the bar is 0.4 times
the existing size. The grab is dropped with blocklist before the advisor is asked, on Deluge and on Usenet."""
import llm_decide as ld

from test_llm_grab_gate import World

aw = __import__('arr-webhook')

GB = 1024 ** 3
SHRINK = {'quality': 'WEBRip-1080p', 'codec': 'x265', 'size_gb': 1.0, 'title': 'Show.S01E03.1080p.WEBRip.x265-GRP',
          'existing_quality': 'WEBDL-1080p', 'existing_codec': 'x264', 'existing_size_gb': 4.7, 'seeders': 50}


def shrinks(**over):
    return ld.hevc_shrinks_picture(dict(SHRINK, **over))


def test_small_hevc_over_x264_at_the_same_resolution_and_tier():
    assert shrinks()
    assert shrinks(quality='HDTV-1080p')
    assert shrinks(codec='AV1')
    assert shrinks(quality='WEBRip-720p')              # lower resolution too
    assert shrinks(size_gb=1.8)                        # 0.38x


def test_not_a_shrink():
    assert not shrinks(size_gb=1.9)                    # 0.40x: about the same picture in x264 terms
    assert not shrinks(quality='WEBRip-2160p')         # higher resolution
    assert not shrinks(quality='Bluray-1080p')         # better source tier
    assert not shrinks(codec='x264')
    assert not shrinks(existing_codec='x265')
    assert not shrinks(existing_codec=None)
    assert not shrinks(existing_size_gb=None)
    assert not shrinks(quality=None)
    assert not ld.hevc_shrinks_picture(None)


def test_pack_is_compared_per_episode_when_only_some_have_files():
    # 10-episode pack of 10 GB against 4 existing files of 4.7 GB each: 1.0 vs 4.7 per episode.
    assert shrinks(size_gb=10.0, existing_size_gb=18.8, episodes=10, episodes_with_file=4)
    assert not shrinks(size_gb=20.0, existing_size_gb=18.8, episodes=10, episodes_with_file=4)


def test_gate_rejects_and_says_why():
    assert ld.apply_hard_rules('upgrade_gate', 'allow', dict(SHRINK)) == ('reject', 'hevc_shrinks_picture')
    assert ld.apply_hard_rules('upgrade_gate', 'allow', dict(SHRINK, size_gb=3.0)) == ('allow', None)
    assert 'noticeably smaller' in ld.upgrade_comparison(dict(SHRINK))
    assert 'nothing noticeable is lost' in ld.upgrade_comparison(dict(SHRINK, size_gb=3.0))


EXISTING = {'existing_quality': 'WEBDL-1080p', 'existing_codec': 'x264', 'existing_size_gb': 4.7}


def _grab(size_gb, title='Some.Movie.2021.1080p.WEBRip.x265-GRP', quality='WEBRip-1080p'):
    return {'downloadId': 'ABCDEF', 'movie': {'id': 7, 'title': 'Some Movie', 'year': 2021},
            'release': {'releaseTitle': title, 'size': int(size_gb * GB), 'indexer': 'idx',
                        'releaseGroup': 'GRP', 'quality': quality}}


def _veto_world(monkeypatch, dropped=True):
    w = World(monkeypatch)
    w.drops = []
    monkeypatch.setattr(aw, 'HEVC_SHRINK_VETO', True)
    monkeypatch.setattr(aw, '_existing_file_facts', lambda s, d: dict(EXISTING))

    def drop(source, h, remove_from_client, tries=None, blocklist=False):
        w.drops.append((source, h, remove_from_client, blocklist))
        return dropped
    monkeypatch.setattr(aw, '_arr_queue_drop', drop)
    return w


def test_deluge_grab_is_dropped_with_blocklist_before_the_advisor(monkeypatch):
    w = _veto_world(monkeypatch)
    aw.handle_grab(_grab(1.0), 'Radarr')
    assert w.drops == [('Radarr', 'abcdef', True, True)]
    assert w.calls == [] and w.labeled == [] and w.removed == []
    assert 'core.pause_torrent' in w.posts


def test_deluge_grab_without_a_queue_record_is_removed(monkeypatch):
    w = _veto_world(monkeypatch, dropped=False)
    aw.handle_grab(_grab(1.0), 'Radarr')
    assert w.removed == [('abcdef', True)] and w.calls == []


def test_a_fair_sized_hevc_grab_goes_on_to_the_gate(monkeypatch):
    w = _veto_world(monkeypatch)
    aw.handle_grab(_grab(3.0), 'Radarr')
    assert w.drops == [] and [k for k, _, _, _ in w.calls] == ['upgrade_gate']


def test_switch_off_lets_it_through(monkeypatch):
    w = _veto_world(monkeypatch)
    monkeypatch.setattr(aw, 'HEVC_SHRINK_VETO', False)
    aw.handle_grab(_grab(1.0), 'Radarr')
    assert w.drops == [] and [k for k, _, _, _ in w.calls] == ['upgrade_gate']


def test_usenet_grab_is_dropped_before_the_throttle(monkeypatch):
    w = _veto_world(monkeypatch)
    sab = []
    monkeypatch.setattr(aw, '_usenet_throttle_sab', lambda: sab.append(1))
    aw.handle_usenet_grab(_grab(1.0), 'Radarr', 'SABnzbd_nzo_1')
    assert w.drops == [('Radarr', 'SABnzbd_nzo_1', True, True)] and sab == []
    assert 'core.pause_torrent' not in w.posts


def test_usenet_fair_size_goes_on(monkeypatch):
    w = _veto_world(monkeypatch)
    monkeypatch.setattr(aw, '_usenet_throttle_sab', lambda: None)
    aw.handle_usenet_grab(_grab(3.0), 'Radarr', 'SABnzbd_nzo_1')
    assert w.drops == []
