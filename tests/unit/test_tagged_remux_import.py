"""A finished remux of a movie tagged `remux` is imported, not retired as "the library already has it". Synthetic data."""
import pytest

aw = __import__('arr-webhook')
Q = {'web': ('WEBDL-2160p', 2160, 'none'), 'blu': ('Bluray-2160p', 2160, 'none'), 'remux': ('Remux-2160p', 2160, 'remux'),
     'remux1080': ('Remux-1080p', 1080, 'remux')}
NOT_UP = {'reason': 'Not an upgrade for existing movie file. Existing quality: Bluray-2160p. New Quality Remux-2160p.'}


def q(k):
    n, res, mod = Q[k]
    return {'quality': {'name': n, 'resolution': res, 'modifier': mod}}


@pytest.mark.parametrize('new,have,tags,why,sent', [
    ('remux', 'blu', [5], [NOT_UP], True),
    ('remux', 'blu', [], [NOT_UP], False),                             # not tagged: the old rule holds
    ('remux', 'remux', [5], [NOT_UP], False),                          # the library has a remux
    ('remux', 'remux1080', [5], [NOT_UP], True),                       # a 4K remux over an HD one
    ('blu', 'web', [5], [NOT_UP], False),                              # no remux
    ('remux1080', 'blu', [5], [NOT_UP], False),                        # fewer pixels
    ('remux', 'blu', [5], [NOT_UP, {'reason': 'Sample'}], False),      # refused for something else too
])
def test_only_a_wanted_remux_is_imported(monkeypatch, new, have, tags, why, sent):
    posts = []

    class R:
        def __init__(self, p):
            self.p = p

        def json(self):
            return self.p

        def raise_for_status(self):
            pass

    def get(url, **k):
        if url.endswith('/tag'):
            return R([{'id': 5, 'label': 'remux'}, {'id': 6, 'label': 'other'}])
        assert url.endswith('/movie/4')
        return R({'id': 4, 'tags': tags + [6], 'movieFile': {'quality': q(have)}})
    monkeypatch.setattr(aw, 'requests', type('X', (), {'get': staticmethod(get), 'post': staticmethod(lambda url, **k: posts.append(k['json']) or R({}))})())
    monkeypatch.setattr(aw, '_manual_import_candidates', lambda *a: ([{'path': '/d/f.mkv', 'movie': {'id': 4, 'title': 'Synthetic Movie', 'year': 2001},
                                                                       'quality': q(new), 'rejections': why}], False))
    monkeypatch.setattr(aw, '_manual_import_flags', lambda *a: 0)
    monkeypatch.setattr(aw, '_identity_refusal', lambda facts: None)
    ok, detail = aw._try_radarr_manual_import({'downloadId': 'AB', 'movieId': 4, 'title': 'Synthetic.Movie.2001.2160p.Remux'})
    assert ok is sent and len(posts) == sent
    if not sent and len(why) == 1:
        assert detail.startswith(aw.IMPORT_NOT_NEEDED)
