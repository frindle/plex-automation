"""The swap/born pick keeps any copy with English sound: only a dub with no English beside it,
or burned-in subtitles ours lacks, is dropped by name."""
import pytest

from tiering.offload.newznab import english_kept, language_tags

T = "Movie"


@pytest.mark.parametrize("name,ok", [
    ("Movie.2020.2160p.WEB-DL.DDP5.1-GRP", True),                       # no language word: original sound
    ("Movie.2020.MULTi.2160p.UHD.BluRay.Remux-GRP", True),              # MULTi: English beside the dubs
    ("Movie.2020.German.DL.2160p.UHD.BluRay-GRP", True),                # German DL = dual language
    ("Movie.2020.German.Dubbed.DTS.DL.2160p.Remux-GRP", True),
    ("Movie.2020.ENG.CASTELLANO.And.ESP.LATINO.2160p-GRP", True),       # says ENG
    ("Movie.2020.DUAL.2160p.WEB-DL-GRP", True),
    ("Movie.2020.NORDiC.2160p.WEB-DL-GRP", True),                       # Nordic subs, original sound
    ("Movie.2020.German.2160p.WEB-DL-GRP", False),                      # the DL of WEB-DL is no dual tag
    ("Movie.2020.ITA.2160p.BluRay-GRP", False),
    ("Movie.2020.DUBBED.1080p.WEB-DL-GRP", False),
    ("Movie.2020.MULTi.HC.2160p.WEB-DL-GRP", False),                    # burned-in subtitles
])
def test_english_kept(name, ok):
    assert english_kept(name, T) is ok


def test_language_words_ours_has_are_kept():
    ours = language_tags("Movie.2020.KOREAN.1080p.BluRay-GRP", T)
    assert english_kept("Movie.2020.KOREAN.2160p.UHD.BluRay-OTHER", T, ours)
    assert english_kept("Movie.2020.HC.1080p-GRP", T, language_tags("Movie.2020.HC.720p-X", T))


def test_title_word_is_no_tag():
    assert english_kept("The.German.2006.1080p.BluRay-GRP", "The German")
