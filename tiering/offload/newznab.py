"""Newznab client, release parsing and the NZB archive.

Indexers come from the environment: NEWZNAB_INDEXERS is a JSON list of
{"name", "url", "apikey"}, each optionally with "searches_per_day" and "grabs_per_day"
(that indexer's own caps, for one whose API allowance is smaller than the defaults below).
Nothing here logs that value, a request URL or an indexer host. The ``name`` is a label for the caller's own use only; the
restore note in qualify.py never includes it.

Every URL must be https, except http to the local machine (used by tests), and
TLS is 1.2 or newer. NZB grabs are cached per client and spaced
``NEWZNAB_GRAB_INTERVAL`` seconds apart (default 1), because each grab is one
call against the indexer's daily API allowance.

Indexer etiquette (paid indexers ban for abuse). The runner keeps one client for
weeks, so every budget is a rolling 24-hour window kept inside the client; the caller
never resets anything.

- ``NEWZNAB_GRAB_BUDGET`` caps NZB grabs per indexer per 24 hours; default 10. When it
  is spent ``fetch_nzb`` raises ``GrabBudgetSpent``. An indexer's "grabs_per_day" replaces it
  for that indexer.
- ``NEWZNAB_SEARCH_BUDGET`` caps searches per indexer per 24 hours; default 30. When it
  is spent the indexer is skipped (``SearchBudgetSpent``) and the search is partial. An
  indexer's "searches_per_day" replaces it for that indexer.
- ``NEWZNAB_MIN_INTERVAL_S`` is the least time between two requests to one indexer
  (search or grab); default 2.
- An indexer is dropped for 24 hours after 3 errors in a row, and at once on a 429
  (for the ``Retry-After`` time when it gives one, else 24 hours).

Every NZB is kept on disk (``NzbStore``) and is downloaded once.

A budget that is spent, or an indexer that is dropped, makes a check unsure (unchecked,
not failed). Message-ids are compared without ``<>`` or white space, and case-sensitive.
"""
from __future__ import annotations

import email.utils
import gzip
import hashlib
import http.client
import io
import json
import logging
import os
import re
import unicodedata
import ssl
import collections
import contextlib
import datetime
import fcntl
import threading
import time
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field, replace

log = logging.getLogger(__name__)

NZB_MAX = 100 * 1024 * 1024
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
USER_AGENT = "plex-automation-tiering/1.0"


class NewznabError(Exception):
    pass


class GrabBudgetSpent(NewznabError):
    """The NZB grab budget for this indexer is used up for the window."""


class SearchBudgetSpent(NewznabError):
    """The search budget for this indexer is used up for the window."""


class IndexerDropped(NewznabError):
    """This indexer is left alone for the rest of the window (errors, or a 429)."""


class ItemFailed(NewznabError):
    """One release failed (its NZB is gone, or what came back is no NZB): the item's fault,
    not the indexer's. It never counts toward dropping the indexer."""


class NotNzb(ItemFailed):
    """What came back is no NZB (an HTML page, say). One such answer may be a maintenance
    page, so it is only a strike against the release (see ``_mark_bad``)."""


class BadRelease(ItemFailed):
    """This release was found to have no NZB on two different nights; it is not grabbed
    again until the mark expires."""


class IndexersUnavailable(NewznabError):
    """Every indexer is dropped, out of budget or rate limited: try later, nothing is wrong."""


class RateLimited(NewznabError):
    """The indexer answered 429 (too many requests)."""

    def __init__(self, msg: str = "indexer rate limited", retry_after: float | None = None):
        super().__init__(msg)
        self.retry_after = retry_after


WINDOW_S = 24 * 3600.0
_BAD_MAX = 20000       # release ids remembered as having no NZB
_ATTEMPTS_MAX = 20000  # rows whose last qualify attempt is remembered
DROP_AFTER_ERRORS = 3
# A release is called bad (not grabbed again) only after "no NZB" answers on two different
# nights, at least BAD_CONFIRM_S apart. One answer can be a maintenance page, and a release
# that is wrongly shut out costs a whole row; two nights apart is cheap and rules that out.
# A confirmed mark expires after BAD_TTL_S without a new strike, so a release that comes
# back is tried again; a valid NZB clears the mark at once.
BAD_CONFIRM_S = 12 * 3600.0
BAD_TTL_S = 7 * 24 * 3600.0
# When one indexer answers with non-NZB bodies for this many different releases within
# RUN_WINDOW_S and has given no NZB in between, the indexer is the problem (down, or an error
# page for everything): it is dropped like any failing indexer and no release is marked.
INDEXER_WIDE_AFTER = 4
RUN_WINDOW_S = 3600.0


def check_url(url: str) -> urllib.parse.SplitResult:
    """Allow https anywhere, and http only to the local machine."""
    u = urllib.parse.urlsplit(url)
    if u.scheme == "https" and u.hostname:
        return u
    if u.scheme == "http" and u.hostname in _LOCAL_HOSTS:
        return u
    raise NewznabError("indexer url must be https (http only to localhost)")


def tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect may not step down to plain http or to another scheme."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            check_url(urllib.parse.urljoin(req.full_url, newurl))
        except NewznabError:
            raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp) from None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass(frozen=True)
class Indexer:
    name: str
    url: str = field(repr=False)
    apikey: str = field(repr=False)
    # this indexer's own caps per rolling 24 hours; None = the client's (environment) default
    search_budget: int | None = None
    grab_budget: int | None = None


@dataclass(frozen=True)
class Release:
    title: str
    guid: str
    size: int
    indexer: str  # label only
    resolution: int
    link: str = field(default="", repr=False)  # may carry the key; never log
    # What the indexer says the listing is (its tvdbid, season and episode attributes), None
    # when it does not say. Not part of the listing's identity.
    tvdbid: int | None = field(default=None, compare=False, repr=False)
    imdb: int | None = field(default=None, compare=False, repr=False)  # its imdb attribute, digits only
    season: int | None = field(default=None, compare=False, repr=False)
    episode: int | None = field(default=None, compare=False, repr=False)
    # Found by the episode search's title fallback (the indexer did not know the tvdbid): a
    # same-named show may be in it, so it is never a restore path or a twin
    fallback: bool = field(default=False, compare=False, repr=False)
    # Found by the anime search by title and absolute number: no id filtered it, so a year or
    # word between its title and episode must be the row's own (``title_matches(strict=True)``)
    no_id: bool = field(default=False, compare=False, repr=False)
    # The indexer's own "password" attribute: 1 or 2 means it says the set is passworded
    password: int | None = field(default=None, compare=False, repr=False)
    # When the upload was posted to Usenet (the listing's ``usenetdate``, epoch seconds), None when it says none
    usenetdate: float | None = field(default=None, compare=False, repr=False)

    @property
    def passworded(self) -> bool:
        return self.password in (1, 2)


def load_indexers(raw: str | None = None) -> list[Indexer]:
    raw = os.environ.get("NEWZNAB_INDEXERS", "") if raw is None else raw
    if not raw.strip():
        return []
    try:
        items = json.loads(raw)
        out = [Indexer(str(i["name"]), str(i["url"]), str(i["apikey"]),
                       _cap(i.get("searches_per_day")), _cap(i.get("grabs_per_day")))
               for i in items]
    except (ValueError, KeyError, TypeError, AttributeError):
        out = None  # raised below: the error that got us here holds the keys
    if out is None:
        raise NewznabError("NEWZNAB_INDEXERS is not a valid list")
    names = [ix.name for ix in out]
    if len(set(names)) != len(names):  # budgets, drops and strikes are kept by name
        raise NewznabError("NEWZNAB_INDEXERS has two indexers with the same name")
    return out


def _cap(v) -> int | None:
    """An indexer's optional daily cap: absent/null = the default, else a whole number >= 0."""
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, str)):
        raise ValueError("cap")
    n = int(v)
    if n < 0:
        raise ValueError("cap")
    return n


_RES = re.compile(r"(?<![0-9])(2160|1080|720|576|480)[pi]?(?![0-9])", re.I)


def parse_resolution(title: str) -> int:
    """Vertical resolution from a release title; 0 when it does not say."""
    m = re.search(r"(?i)(?<![0-9])(2160|1080|720|576|480)[pi]", title)  # "UHD.BluRay.1080p" is a 1080p encode
    if not m and re.search(r"(?i)(?<![a-z0-9])(4k|uhd)(?![a-z0-9])", title):
        return 2160
    m = m or _RES.search(title)
    return int(m.group(1)) if m else 0


# The listing attributes kept on a Release, and the forms an indexer writes them in: "S02",
# "2", "E05", "05". Anything else ("05/12" for a daily show, a tvdbid of 0) is not said.
_SAID = {"tvdbid": re.compile(r"0*([1-9][0-9]{0,9})"), "season": re.compile(r"[sS]?0*([0-9]{1,4})"),
         "episode": re.compile(r"[eE]?0*([0-9]{1,4})"), "imdb": re.compile(r"(?:tt)?0*([1-9][0-9]{0,9})")}


_TOTAL = re.compile(rb'<(?:\w+:)?response\b[^>]*?\btotal="(\d+)"')


def _total(raw: bytes) -> int | None:
    """The listings the site says the query has (its response total), None when it says nothing."""
    m = _TOTAL.search(raw)
    return int(m.group(1)) if m else None


def _is_complete(total: int | None, read: int, last_sent: int, limit: int, pages: int = 2) -> bool:
    if total is not None:  # a total equal to one full page may be the page size, not the count
        return read >= total and not (pages == 1 and total == limit == read)
    return last_sent < limit


def _too_big(total: int | None, limit: int, maxp: int, waiting: int) -> bool:
    """A season question that would read more pages than it may, or as many as there are waiting
    episodes (asking them one by one is no dearer): not read further."""
    need = -(-total // limit) if total else 0
    return bool(waiting) and (need > maxp or need >= waiting)


def _said_int(name: str, value: str | None) -> int | None:
    m = _SAID[name].fullmatch((value or "").strip())
    return int(m.group(1)) if m else None


# Letters with no accent mark that NFKD leaves whole, spelled the way release names write them.
_FOLD = str.maketrans({"æ": "ae", "œ": "oe", "ø": "o", "ß": "ss", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "ı": "i"})


def fold(s: str) -> str:
    """Lower case with accents taken off: release names are ASCII ("The.Protege" for "The Protégé",
    "Pokemon" for "Pokémon"), so a title's accented letter must match its plain one."""
    s = unicodedata.normalize("NFKD", s.lower().translate(_FOLD))
    return "".join(c for c in s if not unicodedata.combining(c))


def _clean(s: str) -> str:
    # Release names drop apostrophes ("Greys.Anatomy") and often spell out "&" ("Law.and.Order").
    s = re.sub(r"['’`]", "", fold(s)).replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


# First word after a title that shows the title is over (year, episode, quality, source).
_STOP = re.compile(
    r"^(?:(?:19|20)\d{2}|s\d{1,3}(?:e\d{1,3})?|\d{1,2}x\d{2,3}|2160p?|1080[pi]?|720p?|576p?|480p?"
    r"|4k|uhd|bluray|blu|bdrip|brrip|web|webdl|webrip|hdtv|dvdrip|dvd|remux|x264|x265|h264"
    r"|h265|hevc|avc|repack|proper|internal|extended|unrated|remastered|hdr|hdr10|dv)$")


_TAIL_QUAL = re.compile(r"\s*\((?:(?:19|20)\d{2}|[A-Za-z]{2})\)\s*$")
_LEAD_GROUP = re.compile(r"^\s*\[[^\]]*\]\s*")
_DATE = re.compile(r"(?<![0-9])((?:19|20)\d{2})[ ._-](0?[1-9]|1[0-2])[ ._-](0?[1-9]|[12][0-9]|3[01])(?![0-9])")


def _qualifier(title: str) -> str | None:
    """The cleaned "(2019)" or "(US)" the arr adds to a title, None when it adds none."""
    m = _TAIL_QUAL.search(title or "")
    return _clean(m.group(0).strip(" ()")) if m and _TAIL_QUAL.sub("", title or "").strip() else None


def base_title(title: str) -> str:
    """A series title as the arr shows it, without the "(2019)" or "(US)" it adds to tell
    same-named shows apart; release names do not carry it in that form."""
    t = _TAIL_QUAL.sub("", title or "")
    return t or title or ""


def _squash(s: str) -> str:
    """Join runs of single letters ("q r s t" from "Q.R.S.T.") into one word."""
    out, run = [], []
    for w in s.split():
        if len(w) == 1 and w.isalpha():
            run.append(w)
            continue
        if run:
            out.append("".join(run))
            run = []
        out.append(w)
    if run:
        out.append("".join(run))
    return " ".join(out)


def _title_key(s: str) -> str:
    return _squash(_clean(s))


def _drop_the(s: str) -> str:
    return s[4:] if s.startswith("the ") and len(s) > 4 else s


def _forms_q(title: str, alt_titles=()) -> list[tuple[str, str | None]]:
    """(form, qualifier) pairs: ``qualifier`` is the "(year)" / "(country)" a form had taken
    off its title, which a release naming the show may repeat but may not contradict."""
    out: list[tuple[str, str | None]] = []
    for t in [title, *(alt_titles or ())]:
        if not isinstance(t, str) or not t.strip():
            continue
        for cand, qual in ((t, None), (base_title(t), _qualifier(t))):
            k = _title_key(cand)
            for f in (k, _drop_the(k)):
                if f and all(f != g for g, _ in out):
                    out.append((f, qual))
    return out


def title_forms(title: str, alt_titles=()) -> list[str]:
    """Every cleaned way a release may spell a series: its title, the title without the
    arr's "(year)" / "(country)" suffix, each alternate title (the arr's own list of scene
    and foreign names) the same way, each also without a leading "The"."""
    return [f for f, _ in _forms_q(title, alt_titles)]


def _rests_q(release_title: str, forms) -> list[tuple[str, str | None]]:
    """Every (rest, qualifier) a form that fits gives, longest form first: a title that
    extends another ("Zorb" and "Zorb Nights") fits both, and only one reading may match."""
    rel = _title_key(_LEAD_GROUP.sub("", release_title or ""))
    out = []
    for want, qual in sorted(forms, key=lambda f: -len(f[0])):
        if rel == want:
            out.append(("", qual))
        elif rel.startswith(want + " "):
            out.append((rel[len(want):].strip(), qual))
    return out


def _rest_q(release_title: str, forms) -> tuple[str, str | None] | None:
    """What follows the title in the release name (cleaned), and the qualifier its form
    took off, by the longest form that fits. The release's own leading "The" is not dropped:
    "The.Zorb" is not a release of "Zorb"."""
    got = _rests_q(release_title, forms)
    return got[0] if got else None


def _rest_of(release_title: str, forms: list[str]) -> str | None:
    got = _rest_q(release_title, [(f, None) for f in forms])
    return None if got is None else got[0]


def _lead_ok(rest: str, qual: str | None, year, keep=None) -> str | None:
    """``rest`` without a leading year or country word, or None when the one there
    contradicts the qualifier a stripped "(2003)" / "(US)" suffix was ("Gloop.Town.1978" is not
    "Gloop Town (2003)"; the row's own year is allowed too). A title that took nothing off
    lets a leading year or two-letter word go, as a release may carry one."""
    m = re.match(r"((?:19|20)\d{2}|[a-z]{2})(?= |$)", rest)
    if not m:
        return rest
    lead = m.group(1)
    if keep is not None and lead == str(keep):
        return rest  # an absolute number that looks like a year
    if qual is not None:
        allowed = {qual} | ({str(year)} if year else set())
        if lead not in allowed:
            return None
    return rest[m.end():].strip()


def title_matches(release_title: str, title: str, year: int | None = None,
                  season: int | None = None, episode: int | None = None, *,
                  alt_titles=(), air_date: str | None = None, absolute: int | None = None,
                  alt_numbers=(), span: int = 0, strict: bool = False, year_slack: int = 0) -> bool:
    """True when ``release_title`` is a release of the same title (and episode).

    With no year (and no episode) there is nothing to tell "Movie" from "Movie Two"
    but the title itself, so the cleaned title must match exactly: what follows it
    must be a year, an episode or a quality tag, not more title words.

    An episode is told by season and episode number (``alt_numbers``: the numbers the file
    was released under, when the arr numbers it differently now), by air date for a daily
    show, or by absolute number for an anime. The title may be spelled any way
    ``title_forms`` lists (the arr's alternate titles included); a season 0 special is a
    season like another. When a title's "(year)" or "(country)" suffix was taken off to
    match, a year or country in the release must be that suffix (or the row's year).

    ``span`` is how many episodes after ``episode`` the file holds (1 for a two-episode
    "S01E01-E02" file): the release must hold the same ones, no fewer and no more. A range or
    batch is never one episode.

    ``strict`` is for a listing no id filtered (the anime search by title and number): a year
    or word between the title and the episode must be the one the row's own title took off
    ("Title.2019.S01E05" and "Title.GT.S01E05" are other shows), as for the absolute number.
    """
    raw = _LEAD_GROUP.sub("", release_title or "")
    for rest, qual in _rests_q(release_title, _forms_q(title, alt_titles)):
        if _rest_matches(rest, qual, raw, year, season, episode, air_date, absolute, alt_numbers,
                         int(span or 0), strict, year_slack):
            return True
    return False


def _strict_lead(rest: str, qual, keep=None) -> str | None:
    """``rest`` without a leading year or two-letter word, when that is the "(2019)" / "(US)"
    the row's own title took off; None when it is another, or when the title took a year off
    and the release has none (``_year_agrees``). For a listing no id filtered."""
    if not _year_agrees(rest, qual, keep):
        return None
    m = re.match(r"((?:19|20)\d{2}|[a-z]{2})(?= |$)", rest)
    if not m or (keep is not None and m.group(1) == str(keep)):
        return rest
    return rest[m.end():].strip() if m.group(1) == qual else None


# What joins two episode numbers of a range ("-", "~", "to"), with spaces, dots or underscores
# around it ("01 - 12", "01_-_12", "01.to.12")
_SEP = r"[\s._]*(?:[-~\u2013]|(?<![a-z0-9])to(?![a-z0-9]))[\s._]*"
# one more episode number after another: a range ("01-12", "E01-E12", "01 ~ 12"), a run of
# them ("E01E02", "E01.E02"), a batch or a multi-episode file
_TAIL = re.compile(rf"(?:(?P<sep>{_SEP})(?P<e1>ep|e)?|[\s._]*(?P<e2>ep|e))0*(?P<n>[0-9]{{1,4}})"
                   rf"(?:v\d)?(?![0-9])(?!(?!e)[a-z])", re.I)
_BATCH_WORD = re.compile(r"(?:complete|batch|season|multi|dual|aac|ac3|eac3|flac|bd|dd5|ddp5"
                         r"|english|japanese|eng|jpn|dub|dubbed|sub|subs|subbed|end)$")


def _span_ends(prefix: str, raw: str, ep: int) -> list[int]:
    """The last episode each place ``prefix`` (episode ``ep``) is found at in ``raw`` holds:
    ``ep`` for one episode, a higher number for a range, a run or a batch ("E01-E02",
    "E01E02", "01-12", "01 ~ 12", "01_-_12", "01.to.12"). A bare number after a spaced
    separator that begins an episode title ("S01E02 - 100 Days") is no range: it counts when it
    has an "E", is joined to the first one without a space ("01-12", "01~12"), no word follows
    it, or the word is a quality, language or batch tag."""
    ends = []
    for m in re.finditer(prefix, raw, re.I):
        end, pos = ep, m.end()
        while (t := _TAIL.match(raw, pos)) is not None and int(t.group("n")) > end:
            if not (t.group("e1") or t.group("e2") or t.group("sep") in ("-", "~", "\u2013")):
                w = re.match(r"[\s._-]*([a-z][a-z0-9]*)", raw[t.end():], re.I)
                word = w.group(1).lower() if w else ""
                if w and not (_STOP.match(word) or _BATCH_WORD.match(word)):
                    break  # the episode's title begins with a number
            end, pos = int(t.group("n")), t.end()
        ends.append(end)
    return ends


def _holds(prefix: str, raw: str, ep: int, span: int = 0) -> bool:
    """Does ``raw`` hold episodes ``ep`` to ``ep + span`` where ``prefix`` is found, no fewer and
    no more: one episode is not a range or batch, and a two-episode file ("S01E01-E02") is
    not its first episode alone."""
    return max(_span_ends(prefix, raw, ep), default=ep) == ep + span


def _in_episode(r, season: int, episode: int) -> bool:
    """Is a listing of the season one of episode ``episode``: by its own season and episode
    attributes, else by its name, which also holds a double episode ("S01E01E02", "1x01-02")."""
    if (r.season, r.episode) == (season, episode):
        return True
    for m in re.finditer(rf"(?<![0-9a-z])(?:s0*{int(season)}[ ._]?e|{int(season)}x)0*([0-9]+)", r.title or "", re.I):
        first = int(m.group(1))
        if first == episode or first < episode <= max(_span_ends(_ep_prefix(season, first), r.title, first)):
            return True
    return False


def _ep_prefix(sn: int, ep: int) -> str:
    return rf"(?:s0*{int(sn)}[ ._]?e0*{int(ep)}|(?<![0-9]){int(sn)}x0*{int(ep)})(?![0-9])"


def _abs_prefix(a: int) -> str:
    return rf"(?<![0-9a-z])(?:e|ep[ ._]?|episode[ ._])?0*{int(a)}(?:v\d)?(?![0-9])"


def episode_span(name: str, season: int | None = None, episode: int | None = None,
                 absolute: int | None = None) -> int:
    """How many episodes after the first a release name holds: 1 for "S01E01-E02",
    "S01E01E02" or an anime's "Title - 05-06", 0 for one episode (or a name without the
    number). Read at the name's own season and episode, else at its absolute number."""
    raw = _LEAD_GROUP.sub("", name or "")
    places = []
    if season is not None and episode is not None:
        places.append((_ep_prefix(season, episode), int(episode)))
    if absolute is not None:
        places.append((_abs_prefix(absolute), int(absolute)))
    for prefix, first in places:
        ends = _span_ends(prefix, raw, first)
        if ends:
            return max(ends) - first
    return 0


def _year_agrees(rest: str, qual, absolute) -> bool:
    """An anime is told by title and number alone, so a year must not tell two shows apart
    wrongly: a release with a year after a title the row has no year for, or none after a title
    the row's "(year)" was taken off, is another show's ("Title (2019) - 05" is not "Title - 05")."""
    m = re.match(r"((?:19|20)\d{2})(?= |$)", rest)
    if m and absolute is not None and m.group(1) == str(int(absolute)):
        return True  # an absolute number that looks like a year
    if m:
        return qual is not None and m.group(1) == qual
    return qual is None or not re.fullmatch(r"(?:19|20)\d{2}", qual)


def _absolute_matches(rest: str, qual, raw: str, a: int, span: int = 0) -> bool:
    """``rest`` is episode ``a`` of an anime by its absolute number ("Title - 123", "E123").
    An anime is searched by title and number alone, with no id to filter the listings, so the
    number must follow the title: a word between them names another show ("Title GT - 123",
    "Title II - 123") unless it is the "(US)" / "(2019)" the row's own form took off. A number
    with a ".5" after it ("05.5") is the recap between two episodes, not the first one. The
    release holds ``a`` to ``a + span`` (``_holds``): a batch is no episode."""
    if not _year_agrees(rest, qual, a):
        return False
    bodies = [rest]
    lead = re.match(r"((?:19|20)\d{2}|[a-z]{2})(?= |$)", rest)
    if lead and qual is not None and lead.group(1) == qual:
        bodies.append(rest[lead.end():].strip())
    for body in bodies:
        m = re.match(rf"(?:e|ep ?|episode )?0*{a}(?:v\d)?(?![0-9])(?!x[0-9])", body)
        if not m:
            continue
        half = re.match(r" ([0-9])(?: |$)", body[m.end():])
        if half and re.search(rf"(?<![0-9])0*{a}(?:v\d)?\.{half.group(1)}(?![0-9a-z])", raw):
            continue
        if _holds(_abs_prefix(a), raw, a, span):
            return True
    return False


def _rest_matches(rest, qual, raw, year, season, episode, air_date, absolute, alt_numbers,
                  span=0, strict=False, year_slack=0) -> bool:
    nums = [(season, episode), *alt_numbers] if season is not None and episode is not None \
        else list(alt_numbers)
    if nums or air_date or absolute is not None:
        if air_date:
            m = re.fullmatch(r"((?:19|20)\d{2})-(\d{2})-(\d{2})", air_date.strip())
            drest = rest[3:] if re.match(r"[a-z]{2} ", rest) and qual in (None, rest[:2]) else rest
            if m and re.search(rf"^{m.group(1)} 0*{int(m.group(2))} 0*{int(m.group(3))}(?![0-9])", drest):
                return True
        body = _strict_lead(rest, qual, absolute) if strict else _lead_ok(rest, qual, year, keep=absolute)
        for sn, ep in nums if body is not None else ():
            if re.search(rf"^(?:s0*{int(sn)}e0*{int(ep)}|{int(sn)}x0*{int(ep)})(?![0-9])", body) \
                    and _holds(_ep_prefix(sn, ep), raw, int(ep), span):
                return True
        return absolute is not None and _absolute_matches(rest, qual, raw, int(absolute), span)
    if year:
        first = rest.split(" ", 1)[0]
        return first == str(year) or (bool(year_slack) and re.fullmatch(r"(?:19|20)[0-9]{2}", first) is not None
                                      and abs(int(first) - int(year)) <= year_slack)
    return rest == "" or _STOP.match(rest.split(" ", 1)[0]) is not None


# A word after "S01" that says the release is not the season's pack: one episode, extras
_NOT_PACK = re.compile(r"(?:e\d*|ep\d*|extras?|bonus|featurettes?|part|pt\d*|disc\d*|sample)(?: |$)")


def pack_matches(release_title: str, title: str, season: int, alt_titles=(), *,
                 strict: bool = False) -> bool:
    """True when ``release_title`` is a season pack that holds ``season`` of the series: "S02",
    "Season 2", a range "S01-S04" or "S01 S04", or a complete-series pack. A single episode
    ("S02E05", "S02.E05"), extras or one part of a season are not a pack. ``strict`` as for
    ``title_matches``."""
    return any(_pack_rest(r, q, season, strict)
               for r, q in _rests_q(release_title, _forms_q(title, alt_titles)))


def _pack_rest(rest: str, qual, season: int, strict: bool = False) -> bool:
    rest = _strict_lead(rest, qual) if strict else _lead_ok(rest, qual, None)
    if rest is None:
        return False
    c = re.match(r"complete(?: |$)", rest)
    if c:
        rest = rest[c.end():]
        if not re.match(r"s\d|season \d", rest):
            return True  # the complete series; "complete season 2" holds the season it names
    m = re.match(r"(?:s0*(\d+)(?![0-9e])|season 0*(\d+)(?![0-9]))(?: (?:to )?s0*(\d+)(?![0-9e]))?", rest)
    if not m:
        return False
    if _NOT_PACK.match(rest[m.end():].strip()):
        return False
    lo = int(m.group(1) or m.group(2))
    hi = int(m.group(3)) if m.group(3) else lo
    return lo <= int(season) <= hi


# Words after the title that name the cut. Two names with different sets are different cuts.
_EDITIONS = (
    ("extended", r"extended"),
    ("unrated", r"unrated|uncensored"),
    ("uncut", r"uncut"),
    ("directors cut", r"directors (?:cut|edition)"),
    ("theatrical", r"theatrical"),
    ("final cut", r"final cut"),
    ("ultimate", r"ultimate (?:cut|edition)"),
    ("special edition", r"special edition"),
    ("collectors", r"collectors (?:cut|edition)"),
    ("anniversary", r"anniversary"),
    ("imax", r"imax"),
    ("open matte", r"open matte"),
    ("remastered", r"remastered|restored"),
    ("redux", r"redux"),
    ("rogue cut", r"rogue cut"),
    ("despecialized", r"despecialized"),
    ("workprint", r"workprint"),
    ("3d", r"3d|hsbs|hou|sbs"),
)
_EDITION_RES = tuple((k, re.compile(rf"(?<![a-z0-9])(?:{p})(?![a-z0-9])")) for k, p in _EDITIONS)
# Words after the title that say the sound is not the original language alone
_LANG_SAME = {"truefrench": "french", "vff": "french", "vfq": "french", "vostfr": "french",
              "ita": "italian", "espanol": "spanish", "castellano": "spanish",
              "latino": "spanish", "dublado": "portuguese", "flemish": "dutch",
              "mandarin": "chinese", "cantonese": "chinese", "hardsub": "hc", "korsub": "hc"}
_LANG_RE = re.compile(
    r"(?<![a-z0-9])(german|french|truefrench|vostfr|vff|vfq|italian|ita|spanish|espanol"
    r"|castellano|latino|dutch|flemish|nordic|danish|swedish|norwegian|finnish|polish|czech"
    r"|hungarian|russian|ukrainian|turkish|hindi|tamil|telugu|korean|japanese|chinese|mandarin"
    r"|cantonese|portuguese|dublado|multi|dual|dubbed|subbed|korsub|hardsub|hc)(?![a-z0-9])")


def _after_title(name: str, title: str | None) -> str:
    """The cleaned name without the title in front: a title word ("Uncut ...") is no tag."""
    rest = _rest_of(name, title_forms(title or ""))
    return _clean(name) if rest is None else rest


def edition_of(name: str, title: str | None = None) -> frozenset:
    """The cut a release name says it is (extended, unrated, IMAX, 3D, ...); empty for the
    plain cut. `title` is taken off the front first."""
    rest = _after_title(name, title)
    return frozenset(k for k, rx in _EDITION_RES if rx.search(rest))


def language_tags(name: str, title: str | None = None) -> frozenset:
    """The language words of a release name (GERMAN, MULTi, DUBBED, hardcoded subtitles, ...);
    empty when the name says nothing, which is the original sound."""
    rest = _after_title(name, title)
    return frozenset(_LANG_SAME.get(w, w) for w in _LANG_RE.findall(rest))


_NOT_DUB = frozenset({"multi", "dual", "subbed", "hc", "nordic"})
# ENG/ENGLISH, or the German "DL" (dual language) tag, but not the DL of WEB-DL ("web dl" once cleaned)
_ENG_OR_DL = re.compile(r"(?<![a-z0-9])(?:eng|english|(?<!web )dl)(?![a-z0-9])")


def english_kept(name: str, title: str | None = None, own: frozenset = frozenset()) -> bool:
    """Only English sound matters: false when the name adds burned-in subtitles ours lacks, or
    a dub with no English beside it (a language word or DUBBED, and no MULTi, DUAL, DL or ENG).
    `own` is language_tags of our file's name; a name with no language word ours lacks is kept."""
    tags = language_tags(name, title)
    extra = tags - own
    if "hc" in extra:
        return False
    if not extra - _NOT_DUB:
        return True
    return bool(tags & {"multi", "dual"}) or bool(_ENG_OR_DL.search(_after_title(name, title)))


class SearchResult(list):
    """A list of releases that also says how complete the search was.

    ``failed`` is how many indexers did not answer and ``total`` how many were
    asked. ``partial`` is true when at least one failed. (When all fail, search
    raises instead.)
    """

    failed: int = 0
    total: int = 0
    saved: bool = False  # from answers on disk older than SEARCH_KEEP_S: newer listings may exist

    @property
    def partial(self) -> bool:
        return self.failed > 0


def _env_num(name: str, default, cast=float):
    try:
        v = cast(os.environ.get(name, default))
    except (TypeError, ValueError):
        v = default
    return v


def _retry_after(headers, now=time.time) -> float | None:
    """Seconds an indexer asked us to wait: ``Retry-After`` as a number or an HTTP date.
    None when it is absent or cannot be read."""
    try:
        v = headers.get("Retry-After") if headers is not None else None
    except Exception:  # noqa: BLE001
        return None
    if v is None:
        return None
    v = str(v).strip()
    try:
        secs = float(v)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(v)
            secs = when.timestamp() - now()
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
    if secs != secs or secs in (float("inf"), float("-inf")):
        return None
    return max(0.0, secs)


# newznab error codes that mean "over a limit" (API or grab limit reached, account trouble)
_LIMIT_WORDS = re.compile(r"(?i)\b(?:\d{1,6}|api|calls?|hits?|requests?|grabs?|downloads?|limit\w*|quota|too|many|exceeded|reached|"
                          r"per|daily|hourly|day|hours?|minutes?|seconds?|wait|again|reset|ip|account|user|bann?ed|blocked)\b")

# styles, tags (an <error description="..."> stays), links and addresses
_NOT_SAID = re.compile(r"(?is)<(style|script)\b.*?</\1>|<(?!error)[^>]*>|https?://\S+|\d+(?:\.\d+){3}|[0-9a-f]*:[0-9a-f:]*:[0-9a-f]*")


def _limit_words(e) -> str:
    """What a 429 says about the limit: numbers and these words only, as its page may name the site or the key."""
    try:
        body = e.read(4096).decode("utf-8", "replace")
        said = " ".join(_LIMIT_WORDS.findall(_NOT_SAID.sub(" ", body)))
    except (OSError, ValueError, http.client.HTTPException):
        return ""
    return f": {said[:120]}" if said else ""


_LIMIT_CODES = frozenset({"429", "500", "501"})


_CACHE_ENTRIES = 16
_CACHE_BYTES = 64 * 1024 * 1024


# A search reads up to this many pages of ``limit`` releases (each page spends one search):
# a popular title has more than 100 releases and the exact one can sit on page 2 (e2e 0442).
SEARCH_PAGES = 3

# A complete answer is kept this long: the replacement search that follows a refusal, and the
# season pack search of a season's next episodes, ask the same again (homelab-dr 5469zzzm).
SEASON_PAGES = 10  # most pages one season question reads (and never more than the season's waiting episodes)
SEARCH_KEEP_S = 6 * 3600.0
_SEARCHES_KEPT = 64
# On disk it is used longer when it settles the question (see ``search``), but less long than the
# retry waits (7 days): what they wait for is a new listing.
SEARCH_SAVED_S = 6 * 86400.0
_KEY_MARK = b"@APIKEY@"  # stands for the API key in a saved answer
_SEARCH_END = ".search.gz"  # a saved answer, beside the NZBs in the store


NZB_KEEP_S = 30 * 86400.0  # a kept JSON mark, since its last use; an NZB is never purged by age (the list below)
NZB_STORE_MAX = 10 * 1000 ** 3  # bytes on disk; the longest unused go first
VOID_WAIT_S = 3600.0  # after a request the site may not have counted (429, 5xx, refused), the same NZB waits this long; 3 in a row: NZB_RETRY_S
NZB_RETRY_S = 86400.0  # a download that broke off may be tried once more, this long after
_KEY_PARAMS = {"apikey", "api_key", "r", "i", "del", "o"}  # a person's key or a view option, not the NZB's name


class NzbRefused(GrabBudgetSpent):
    """No NZB is downloaded now: the list is not usable, or the site is stopped (nzb-brake). Callers treat it as
    "not checked" (the grab budget kind), never as a dead release."""


class NzbWait(GrabBudgetSpent):
    """This NZB was requested and did not arrive: one more try only after NZB_RETRY_S (unsure, not dead)."""


class NzbTaken(NzbWait):
    """Radarr or Sonarr took this NZB from the site: not downloaded again by us, whoever took it (unsure, never dead)."""


def _refused(e: BaseException) -> bool:
    r = getattr(e, "reason", e)
    return isinstance(r, (ConnectionRefusedError, socket.gaierror))


def _counted(e: BaseException) -> bool:
    """Whether the site may have counted the request as a download: not a 429, a 5xx or a refused connection."""
    c = getattr(e, "counted", None)
    if c is not None:
        return c
    if isinstance(e, ItemFailed):  # "no such item" (404, 410, code 300) and a page that is no NZB: nothing was served
        return False
    if isinstance(e, urllib.error.HTTPError):
        return not (e.code == 429 or e.code >= 500)
    return not _refused(e)


def _canonical(link: str, guid: str | None) -> str:
    """The NZB's name on the list: for a link without a guid its host and id (or path) with the keys
    dropped, so http/https or a changed key is one NZB."""
    sp = urllib.parse.urlsplit(link)
    host = (sp.hostname or "").lower()
    if guid:
        return guid if "://" in guid else f"{host}|{guid}"
    q = sorted((k, v) for k, v in urllib.parse.parse_qsl(sp.query) if k.lower() not in _KEY_PARAMS)
    ids = [v for k, v in q if k.lower() == "id"]
    return f"{host}|id={ids[0]}" if ids else f"{host}|{sp.path}?{urllib.parse.urlencode(q)}"


class NzbStore:
    """Every NZB that was downloaded, kept beside the state file: an indexer closes an account
    that fetches the identical NZB again and again (warning of 12-30: 54 repeats in a day).
    Shared by all threads and processes. Without ``state_path`` nothing is kept.

    ``nzb-grabbed.log`` beside the store is never purged: one line ``name site time outcome`` for
    every request, the ``start`` line synced before it goes out. An NZB on it that is no longer in
    the store is not downloaded again (the release is unusable), a request that broke off is tried
    once more after a day. If one NZB is ever downloaded twice, ``nzb-brake`` stops every download
    from that site until a person deletes the file."""

    def __init__(self, state_path: str | None, wall=None):
        self._wall = wall or (lambda: time.time())  # the client's wall clock: the nights of a test move it
        self.dir = state_path and os.path.join(
            os.path.dirname(os.path.abspath(state_path)), "nzb-cache")
        self.list = state_path and os.path.join(os.path.dirname(self.dir), "nzb-grabbed.log")
        self.brake = state_path and os.path.join(os.path.dirname(self.dir), "nzb-brake")
        self.arr_taken = None  # callable -> guids Radarr/Sonarr took from the sites (arrgrabs.taken); None = not asked
        self._tl = threading.local()
        self._seen: dict[str, list] = {}  # name -> [starts, oks, last start, taken, voids in a row, last void]
        self._reconciled = False  # the kept NZBs were put on the list in this process
        self._off = 0
        self._mu = threading.Lock()

    def fetch(self, link: str, guid: str | None, download, gated: bool = False, urgent: bool = False) -> bytes:
        """The NZB behind ``link``: the kept bytes, else those of ``download()``. A ``gated``
        download calls ``sending()`` itself just before the request goes out."""
        if not self.dir:
            return download()
        legacy, name = self._names(link, guid)
        path = os.path.join(self.dir, name + ".gz")
        old = os.path.join(self.dir, legacy + ".gz")  # kept under the name of before
        raw = self._read(path) or self._read(old)  # without the lock: a viewer never waits behind another download for a kept one
        if raw is None:
            with self._alone(name[:2]):  # a second thread that wants the same NZB waits for it
                raw = self._read(path) or self._read(old)
                if raw is None:
                    key = name
                    name = legacy
                    site = hashlib.sha256((urllib.parse.urlsplit(link).hostname or "").lower().encode()).hexdigest()[:8]
                    self._tl.pend, self._tl.sent, self._tl.urgent = (key, site, name, guid), False, urgent
                    if not gated:
                        self.sending()
                    try:
                        raw = download()
                    except BaseException as e:
                        self._outcome("ok" if getattr(e, "final", False) else "fail" if _counted(e) else "void")
                        raise
                    self._outcome("ok")  # a complete answer, kept or not: one download
                    self._keep(path, raw)
        return raw

    @staticmethod
    def _names(link: str, guid: str | None) -> tuple[str, str]:
        # a guid that is a URL names the NZB whatever proxy it is asked through; hashed: the link holds the API key
        legacy = hashlib.sha256((guid if guid and "://" in guid else f"{urllib.parse.urlsplit(link).hostname}|{guid or link}").encode()).hexdigest()
        return legacy, hashlib.sha256(_canonical(link, guid).encode()).hexdigest()  # one identity: http/https, a changed key

    def has(self, link: str, guid: str | None) -> bool:
        """Is the NZB behind ``link`` kept here?"""
        return bool(self.dir) and any(os.path.exists(os.path.join(self.dir, n + ".gz")) for n in self._names(link, guid))

    def check(self) -> None:
        """Raises when the NZB of the running fetch must not be downloaded (nothing is written)."""
        self._decide(False)

    def sending(self) -> None:
        """Called right before the request: re-checks and writes the synced ``start`` line."""
        self._decide(True)

    def _decide(self, write: bool) -> None:
        key, site, name, guid = self._tl.pend
        born = self.list + ".born"  # written once a complete seed is on disk: a list that is gone or empty after it is never made anew
        has_born = os.path.exists(born)
        arr = self._arr() if guid and self.arr_taken else frozenset()  # read outside the list lock: a slow arr holds nobody
        taken = arr is not None and guid in arr
        if has_born and not os.path.exists(self.list):
            raise NzbRefused("nzb list is gone: no downloads until a person restores it")
        try:
            fd = os.open(self.list, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        except OSError as e:
            raise NzbRefused(f"nzb list not writable ({type(e).__name__}): no downloads") from None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._entry(key)
            if has_born and os.fstat(fd).st_size == 0:
                raise NzbRefused("nzb list is empty: no downloads until a person restores it")
            if not has_born or not self._reconciled:
                self._seed(fd)  # raises when it could not be completed: then no born file, and the next start seeds again
                self._reconciled = True
                if not has_born:
                    open(born, "w").close()
            if site in self._braked():
                raise NzbRefused("nzb downloads from this site are stopped (a repeat was seen): delete nzb-brake")
            ent = [x + y for x, y in zip(self._entry(key), self._entry(name))] if name != key else list(self._entry(key))
            now = self._wall()
            if taken or ent[3]:  # once refused as taken, always: the arrs' history is only their newest grabs
                if not ent[3]:
                    self._append(fd, f"{key}\t{site}\t{int(now)}\ttaken\n")
                log.warning("nzb %s: taken by Radarr/Sonarr from the site already: not downloaded again", key[:10])
                raise NzbTaken("Radarr or Sonarr took this NZB from the site already")
            if arr is None and not getattr(self._tl, "urgent", False):  # somebody waiting for a picture goes on with the saved lines
                raise NzbWait("the arrs' grabs are not read yet")
            if ent[1]:
                log.warning("nzb %s: downloaded before, no longer kept: release unusable", key[:10])
                raise BadRelease("this NZB was downloaded before and is no longer kept")
            if ent[0] >= 2 or (ent[0] == 1 and now - ent[2] < NZB_RETRY_S):
                log.warning("nzb %s: a download was tried (%d): not again yet", key[:10], ent[0])
                raise NzbWait("this NZB was requested before and did not arrive")
            if ent[4] and now - ent[5] < (7 * NZB_RETRY_S if ent[4] >= 10 else NZB_RETRY_S if ent[4] >= 3 else VOID_WAIT_S):  # 429/5xx/refused: the site may still have counted it
                raise NzbWait("this NZB was asked for a moment ago and the site did not answer")
            if write:
                self._append(fd, f"{key}\t{site}\t{int(now)}\tstart\n")
                os.fsync(fd)
                self._tl.sent = True
        except OSError as e:
            raise NzbRefused(f"nzb list not writable ({type(e).__name__}): no downloads") from None
        finally:
            os.close(fd)

    def list_problem(self) -> str:
        """Why no NZB can be downloaded for want of the list ("" when it is fine): gone, emptied, or not writable."""
        if not self.list:
            return ""
        try:
            if os.path.exists(self.list + ".born"):
                if not os.path.exists(self.list):
                    return "gone"
                if os.path.getsize(self.list) == 0:
                    return "empty"
            if (os.path.exists(self.list) and not os.path.exists(self.list + ".born") and os.path.getsize(self.list) > 0
                    and time.time() - os.path.getmtime(self.list) > 600):  # not a seed that another process is writing now
                return "not seeded"
            path = self.list if os.path.exists(self.list) else os.path.dirname(self.list)
            return "" if os.access(path, os.W_OK) else "not writable"
        except OSError:
            return "not writable"

    def taken_count(self, t0: float, t1: float) -> int:
        """NZBs the arrs took that we therefore did not fetch, first refused in [t0, t1)."""
        try:
            with open(self.list, "rb") as f:
                rows = [ln.split("\t") for ln in f.read().decode("utf-8", "replace").splitlines()]
            return len({p[0] for p in rows if len(p) == 4 and p[3] == "taken" and t0 <= float(p[2]) < t1})
        except (OSError, ValueError):
            return 0

    def _arr(self):
        try:
            got = self.arr_taken()
            return None if got is None else frozenset(got)
        except Exception as e:  # noqa: BLE001  # no answer = go on
            log.warning("nzb list: arr grabs not read (%s)", type(e).__name__)
            return frozenset()

    def _seed(self, fd: int) -> None:
        """Every NZB in the store that is not on the list yet counts as downloaded (ok): at the first start (the store is older than
        the list) and at each later start (an older version took some during a rollback). Raises NzbRefused when it could not be written.
        Not seedable: NZBs purged before, and the state file's ``bad`` (keyed by indexer name) and ``attempts`` (by row)."""
        try:
            try:
                with os.scandir(self.dir) as it:
                    rows = [e for e in it if e.name.endswith(".gz") and not e.name.endswith((".json.gz", _SEARCH_END))
                            and e.name[:-3] not in self._seen]
            except (FileNotFoundError, NotADirectoryError):
                rows = []  # no store yet (or none that can be kept): nothing to put on the list
            head = f"#\tseed\t{int(self._wall())}\tseeded\n" if os.fstat(fd).st_size == 0 else ""
            self._append(fd, head + "".join(f"{e.name[:-3]}\tseed\t{int(e.stat().st_mtime)}\tok\n" for e in rows))
            os.fsync(fd)
            if rows:
                log.info("nzb list: %d kept NZBs put on the list", len(rows))
        except OSError as e:
            log.error("nzb list: seed broke off (%s): no downloads until it is complete", type(e).__name__)
            raise NzbRefused(f"nzb list not seeded ({type(e).__name__}): no downloads") from None

    @staticmethod
    def _append(fd: int, text: str) -> None:
        """Whole lines only: after a broken tail line a new one starts on its own line; a short write goes on."""
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            text = "\n" + text
        b = text.encode()
        while b:
            b = b[os.write(fd, b):]

    def _braked(self) -> set:
        try:
            with open(self.brake) as f:
                return {ln.split("\t")[0] for ln in f}
        except OSError:
            return set()

    def _entry(self, key: str) -> list:
        """[starts, oks, last start, taken, voids in a row, last void] of a name, reading only what was appended since the last look."""
        with self._mu:
            with open(self.list, "rb") as f:
                f.seek(self._off)
                data = f.read()
            cut = data.rfind(b"\n") + 1
            for ln in data[:cut].decode("utf-8", "replace").splitlines():
                p = ln.split("\t")
                if len(p) == 4:
                    e = self._seen.setdefault(p[0], [0, 0, 0.0, 0, 0, 0.0])
                    with contextlib.suppress(ValueError):
                        if p[3] == "start":
                            e[0], e[2] = e[0] + 1, float(p[2])
                        elif p[3] == "ok":
                            e[1], e[4] = e[1] + 1, 0
                        elif p[3] == "fail":
                            e[4] = 0
                        elif p[3] == "taken":
                            e[3] += 1
                        elif p[3] == "void":  # the request may not have been counted by the site: not a try, but it waits
                            e[0], e[4], e[5] = max(0, e[0] - 1), e[4] + 1, float(p[2])
            self._off += cut
            return self._seen.get(key, [0, 0, 0.0, 0, 0, 0.0])

    def _outcome(self, what: str) -> None:
        """The last line of a request that went out. A second ``ok`` for one NZB stops the site."""
        pend = getattr(self._tl, "pend", None)
        if not pend or not getattr(self._tl, "sent", False):
            return
        key, site = pend[:2]
        self._tl.sent = False
        try:
            fd = os.open(self.list, os.O_RDWR | os.O_APPEND)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                if what == "ok" and self._entry(key)[1]:
                    self._stop(key, site)
                self._append(fd, f"{key}\t{site}\t{int(self._wall())}\t{what}\n")
            finally:
                os.close(fd)
        except OSError as e:
            log.warning("nzb list: outcome not written (%s)", type(e).__name__)

    def _stop(self, key: str, site: str) -> None:
        log.error("ALERT nzb repeat: one NZB downloaded twice from site %s; all downloads from it stop "
                  "until nzb-brake is deleted", site)
        with contextlib.suppress(OSError), open(self.brake, "a") as f:
            f.write(f"{site}\t{int(self._wall())}\t{key}\n")

    def kept_json(self, name: str):
        """What keep_json kept under this hex name, None when nothing readable is there."""
        raw = self.dir and self._read(os.path.join(self.dir, name + ".json.gz"))
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    def keep_json(self, name: str, obj) -> None:
        """Keep a small JSON beside the NZBs (same retention and size cap)."""
        if self.dir:
            os.makedirs(self.dir, mode=0o700, exist_ok=True)
            self._write(os.path.join(self.dir, name + ".json.gz"), json.dumps(obj).encode())

    @contextlib.contextmanager
    def _alone(self, slot: str):
        fd = None
        try:
            os.makedirs(self.dir, mode=0o700, exist_ok=True)
            fd = os.open(os.path.join(self.dir, f"lock-{slot}"), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as e:
            log.warning("nzb store: no lock (%s)", type(e).__name__)
        try:
            yield
        finally:
            if fd is not None:
                os.close(fd)

    def _read(self, path: str) -> bytes | None:
        try:
            with gzip.open(path) as f:
                raw = f.read()
            with contextlib.suppress(OSError):  # not ours to touch: still the NZB
                os.utime(path)
            return raw or None  # an empty file (a crash while writing) reads as nothing
        except (OSError, EOFError, zlib.error):
            return None

    def _keep(self, path: str, raw: bytes) -> None:
        if b"</nzb>" not in raw[-4096:]:
            return  # cut off on the way: not the whole NZB
        self._write(path, raw)

    def _write(self, path: str, raw: bytes) -> None:
        tmp = f"{path}.{uuid.uuid4().hex}.tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(gzip.compress(raw, 6))
            os.replace(tmp, path)
        except OSError as e:
            log.warning("nzb store: not kept (%s)", type(e).__name__)
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        with contextlib.suppress(OSError):  # another process may trim at the same time
            self._trim()

    def _trim(self) -> None:
        with os.scandir(self.dir) as it:
            files = sorted((st.st_mtime, st.st_size, e.path) for e in it
                           if not e.name.startswith("lock-") for st in (e.stat(),))
        total = sum(size for _, size, _ in files)
        for t, size, path in files:
            nzb = path.endswith(".gz") and not path.endswith((".json.gz", _SEARCH_END))
            keep = SEARCH_SAVED_S if path.endswith(_SEARCH_END) else NZB_KEEP_S
            if total > NZB_STORE_MAX or (not nzb and time.time() - t >= keep):
                if nzb:
                    log.warning("nzb store: over its size, an NZB is dropped (its release becomes unusable)")
                os.unlink(path)
                total -= size


class NewznabClient:
    def __init__(self, indexers: list[Indexer], timeout: float = 30.0,
                 grab_interval: float | None = None, sleep=time.sleep, clock=time.monotonic,
                 grab_budget: int | None = None, search_budget: int | None = None,
                 min_interval: float | None = None, state_path: str | None = None,
                 wall=time.time, on_unreadable=None):
        self.indexers = list(indexers)
        # called with (signal, raw answer) when a feed cannot be read at all (see escalate.py)
        self._on_unreadable = on_unreadable
        self.timeout = timeout
        if grab_interval is None:
            grab_interval = _env_num("NEWZNAB_GRAB_INTERVAL", 1.0)
        self.grab_interval = max(0.0, grab_interval)
        if grab_budget is None:
            grab_budget = _env_num("NEWZNAB_GRAB_BUDGET", 10, int)
        self.grab_budget = max(0, grab_budget)  # per indexer, per rolling 24 hours
        if search_budget is None:
            search_budget = _env_num("NEWZNAB_SEARCH_BUDGET", 30, int)
        self.search_budget = max(0, search_budget)
        if min_interval is None:
            min_interval = _env_num("NEWZNAB_MIN_INTERVAL_S", 2.0)
        self.min_interval = max(0.0, min_interval)
        self._sleep, self._clock = sleep, clock
        self._spent: dict[tuple[str, str], collections.deque] = {}  # (kind, indexer) -> times
        self._last_req: dict[str, float] = {}
        self._errors: dict[str, int] = {}
        self._dropped_until: dict[str, float] = {}
        self._cache: collections.OrderedDict = collections.OrderedDict()  # link -> (ids, raw)
        self._cache_bytes = 0
        self._answers: collections.OrderedDict = collections.OrderedDict()  # query -> (time, releases, complete, pages read, total)
        self._last_grab: float | None = None
        self._lock = threading.RLock()
        self._bg = threading.local()
        self._season_locks: dict = {}  # query -> lock: one thread reads a season, the others take its answer
        self._wall = wall  # the clock that survives a restart (state_path only)
        self._state_path = state_path
        self.archive_index = None  # nzbarchive.ArchiveIndex once attach_archive was called
        self._store = NzbStore(state_path, wall=self._wall)
        self._sync_depth = 0
        self._unsaved = False
        self._clamped = False
        # indexer|guid -> [first, last] wall times of "no NZB" answers (see BAD_CONFIRM_S)
        self._bad: collections.OrderedDict = collections.OrderedDict()
        self._why: dict[str, str] = {}  # indexer|guid -> the one word a mark was struck for
        self._run_bad: dict[str, collections.OrderedDict] = {}  # indexer -> key -> (t, previous)
        self._sig = None  # (mtime_ns, size, inode) of the state file as last read or written
        self._attempts: dict[str, tuple[float, int]] = {}  # row key -> (last, row-fault nights)
        with self._sync():
            pass  # reads the file once at start, writing back any corrected times
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=tls_context()), _SafeRedirect())
        # replaces urllib's default "Python-urllib/3.x", which some indexers' edge (Cloudflare)
        # answers with 403 for every request, caps included
        self._opener.addheaders = [("User-Agent", USER_AGENT)]
        self.grabs = 0
        self.searches = 0
        self._said: dict[int, str] = {}  # indexer place -> why a search last skipped it

    # -- persistence (optional): the budgets must outlive a restart of the runner
    #
    # With ``state_path`` the file is the truth shared by every client (and process) that
    # uses it: each request reloads it under an ``flock``, changes it and writes it back
    # before the lock is let go, so two writers cannot overwrite one another's counts.
    def _to_wall(self, t: float) -> float:
        return self._wall() - (self._clock() - t)

    def _from_wall(self, w: float) -> float:
        return self._clock() - (self._wall() - w)

    def _file_sig(self):
        try:
            st = os.stat(self._state_path)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def _refresh(self) -> None:
        """For a read: reload only when the file changed since this client last read or wrote
        it (a write is atomic, so no lock is needed). A big state file is not parsed per call."""
        with self._lock:
            if not self._state_path or self._sync_depth:
                return
            sig = self._file_sig()
            if sig is not None and sig != self._sig:
                self._load_state()
                if self._clamped:  # corrected times are written back under the lock
                    with self._sync():
                        pass

    @contextlib.contextmanager
    def _sync(self):
        """Hold the state-file lock and reload the file (outermost entry only). Every write
        goes through here, so it always merges with what other processes saved."""
        with self._lock:
            if not self._state_path or self._sync_depth:
                self._sync_depth += 1
                try:
                    yield
                finally:
                    self._sync_depth -= 1
                return
            fd = None
            try:
                fd = os.open(f"{self._state_path}.lock", os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError:
                if fd is not None:
                    os.close(fd)
                fd = None  # no lock file: carry on unlocked
            self._sync_depth = 1
            try:
                self._load_state()
                if self._clamped:  # so the corrected times stick across the next reload
                    self._clamped = False
                    self._save_state()
                yield
            finally:
                self._sync_depth = 0
                if fd is not None:
                    os.close(fd)  # closing releases the flock

    def _load_state(self) -> None:
        """Replace the in-memory state with the file's. Times are clamped to now, so a wall
        clock that was set back cannot leave entries in the future."""
        if not self._state_path or self._unsaved:
            return  # nothing to read, or this client holds changes the file lacks
        sig = self._file_sig()
        try:
            with open(self._state_path, encoding="utf-8") as f:
                d = json.load(f)
            now = self._wall()
            back = float(d.get("saved", now)) > now  # the clock went back since the save
            clamped = back
            spent: dict = {}
            for key, times in (d.get("spent") or {}).items():
                kind, _, name = str(key).partition("|")
                ts = sorted(min(float(w), now) for w in times)
                clamped = clamped or any(float(w) > now for w in times)
                ts = [w for w in ts if now - w < WINDOW_S]
                if kind in ("grab", "search") and ts:
                    spent[(kind, name)] = collections.deque(self._from_wall(w) for w in ts)
            dropped: dict = {}
            for name, w in (d.get("dropped") or {}).items():
                until = float(w)
                if back:  # keep the time that was left, counted from now
                    until = now + max(0.0, until - float(d.get("saved", now)))
                if until > now:
                    dropped[str(name)] = self._from_wall(until)
            errors = {str(n): int(c) for n, c in (d.get("errors") or {}).items()}
            bad = {}
            for k, w in (d.get("bad") or {}).items():
                ttl = []  # a mark's own lifetime, when it is not BAD_TTL_S (see strike)
                if isinstance(w, (list, tuple)):
                    first, last = float(w[0]), float(w[1])
                    if len(w) > 2 and w[2] is not None:
                        ttl = [float(w[2])]
                else:  # a single time: a mark that was confirmed
                    last = float(w)
                    first = last - BAD_CONFIRM_S
                # a clock set back: move both strikes, so the gap between them (what
                # confirms the mark) survives the clamp
                shift = max(0.0, last - now)
                clamped = clamped or shift > 0
                bad[str(k)] = [min(first, last) - shift, last - shift, *ttl]
            attempts = {str(k): (min(float(v[0]), now), int(v[1]))
                        for k, v in (d.get("attempts") or {}).items()}
            why = {str(k): str(v) for k, v in (d.get("why") or {}).items() if str(k) in bad and v}
        except (OSError, ValueError, TypeError, AttributeError, IndexError):
            return  # no file, or an unreadable one: keep what we have
        self._spent, self._dropped_until, self._errors = spent, dropped, errors
        self._bad = collections.OrderedDict(sorted(bad.items(), key=lambda kv: kv[1][1]))
        self._attempts = attempts
        self._why = why
        self._sig = sig
        self._clamped = clamped  # the file holds times from the future: write them back

    def _save_state(self) -> None:
        if not self._state_path:
            return
        now = self._clock()
        d = {"saved": self._wall(),
             "spent": {f"{k}|{n}": [self._to_wall(t) for t in q if now - t < WINDOW_S]
                       for (k, n), q in self._spent.items() if q},
             "dropped": {n: self._to_wall(t) for n, t in self._dropped_until.items() if t > now},
             "errors": {n: c for n, c in self._errors.items() if c},
             "bad": {k: list(v) for k, v in self._bad.items()},
             "why": {k: w for k, w in self._why.items() if k in self._bad},
             "attempts": {k: list(v) for k, v in self._attempts.items()}}
        tmp = f"{self._state_path}.{uuid.uuid4().hex}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._state_path)
            self._unsaved = False
            self._sig = self._file_sig()
        except OSError:
            self._unsaved = True  # a budget that cannot be saved still holds in memory
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # -- per-release and per-row memory (persisted with the rest)
    def _bad_key(self, rel: Release) -> str:
        # the guid, else a hash of the link: the link holds the key and is never kept
        ident = rel.guid or hashlib.sha256(rel.link.encode()).hexdigest()
        return f"{rel.indexer}|{ident}"

    def _mark_bad(self, rel: Release, why: str | None = "no_nzb") -> None:
        """A strike: this release had no NZB just now. It counts as bad (``is_bad``) only once
        a second strike comes at least ``BAD_CONFIRM_S`` after the first."""
        with self._sync():
            key, now = self._bad_key(rel), self._wall()
            old = self._bad.pop(key, None)
            first = old[0] if old and now - old[1] < BAD_TTL_S else now
            self._bad[key] = [first, now]
            if why:
                self._why[key] = why
            while len(self._bad) > _BAD_MAX:
                self._bad.popitem(last=False)
            self._save_state()

    def strike(self, rel: Release, ttl: float | None = None, why: str | None = None) -> None:
        """The release's NZB came back but is unusable (no byte counts, the wrong size). The
        same bytes come back every time, so unlike a missing NZB (maybe a maintenance page)
        there is nothing to confirm: it counts as bad at once, until BAD_TTL_S passes (or
        ``ttl`` seconds, for a mark the caller knows lasts longer). ``why`` is one word for
        the log of a later qualify that passes the listing over (``bad_why``)."""
        with self._sync():
            key, now = self._bad_key(rel), self._wall()
            old = self._bad.pop(key, None)
            if old and len(old) > 2 and now - old[1] < old[2]:
                ttl = max(ttl or BAD_TTL_S, old[2])  # a live longer mark is not cut short
            own = [float(ttl)] if ttl and ttl != BAD_TTL_S else []
            self._bad[key] = [now - BAD_CONFIRM_S, now, *own]
            if why:
                self._why[key] = why
            else:
                self._why.pop(key, None)
            while len(self._bad) > _BAD_MAX:
                self._bad.popitem(last=False)
            self._save_state()

    def suspect(self, rel: Release, why: str | None = None) -> bool:
        """A doubtful mark (not proof): it counts as bad only when a second one comes at least
        ``BAD_CONFIRM_S`` after the first, as for a missing NZB. True once confirmed. Meant for
        a key that is never fetched (so no valid NZB clears it)."""
        self._mark_bad(rel, why)
        return self.is_bad(rel)

    def bad_why(self, rel: Release) -> str | None:
        """The word a live mark was struck for, or None (no mark, or none was given)."""
        if not self.is_bad(rel):
            return None
        with self._lock:
            return self._why.get(self._bad_key(rel))

    def bad_ttl(self, rel: Release) -> float:
        """The lifetime of the release's mark: its own (``strike``'s ``ttl``) or BAD_TTL_S."""
        self._refresh()
        with self._lock:
            e = self._bad.get(self._bad_key(rel))
            return float(e[2]) if e and len(e) > 2 else BAD_TTL_S

    def _clear_bad(self, rel: Release) -> None:
        """A valid NZB came back: forget any strikes against the release."""
        self._refresh()
        if self._bad_key(rel) not in self._bad:
            return
        with self._sync():
            if self._bad.pop(self._bad_key(rel), None) is not None:
                self._why.pop(self._bad_key(rel), None)
                self._save_state()

    def is_bad(self, rel: Release) -> bool:
        self._refresh()
        with self._lock:
            e = self._bad.get(self._bad_key(rel))
            ttl = e[2] if e and len(e) > 2 else BAD_TTL_S
            return bool(e) and e[1] - e[0] >= BAD_CONFIRM_S and self._wall() - e[1] < ttl

    def _indexer_wide(self, rel: Release) -> bool:
        """Strike a release for a non-NZB answer; True when this makes the indexer the
        problem (``INDEXER_WIDE_AFTER`` different releases in a row of non-NZB answers).
        Then the strikes of that run are taken back and the indexer is dropped."""
        with self._sync():
            key, now = self._bad_key(rel), self._clock()
            run = self._run_bad.setdefault(rel.indexer, collections.OrderedDict())
            for k in [k for k, (t, _) in run.items() if now - t > RUN_WINDOW_S]:
                del run[k]
            prev = self._bad.get(key)
            self._mark_bad(rel)
            run.setdefault(key, (now, list(prev) if prev else None))
            if len(run) < INDEXER_WIDE_AFTER:
                return False
            for k, (_, before) in run.items():
                if before is None:
                    self._bad.pop(k, None)
                    self._why.pop(k, None)
                else:
                    self._bad[k] = before
            run.clear()
            self._dropped_until[rel.indexer] = self._clock() + WINDOW_S
            self._save_state()
            return True

    def attempt_info(self, key: str) -> tuple[float, int]:
        """(wall time of the last qualify attempt, nights in a row it was the row's fault)."""
        self._refresh()
        with self._lock:
            return self._attempts.get(key, (0.0, 0))

    def note_attempt(self, key: str, streak: str = "reset") -> int:
        """Record a qualify attempt for a row now. ``streak``: ``add`` (the row's own
        fault), ``keep`` (budget or indexer trouble: not the row's) or ``reset``."""
        with self._sync():
            _, n = self._attempts.get(key, (0.0, 0))
            n = n + 1 if streak == "add" else (n if streak == "keep" else 0)
            self._attempts.pop(key, None)
            self._attempts[key] = (self._wall(), n)
            while len(self._attempts) > _ATTEMPTS_MAX:
                self._attempts.pop(next(iter(self._attempts)))
            self._save_state()
            return n

    # -- etiquette
    def _budget(self, kind: str, name: str) -> int:
        """The cap of one indexer: its own when NEWZNAB_INDEXERS gives one, else the default."""
        for ix in self.indexers:
            if ix.name == name:
                own = ix.search_budget if kind == "search" else ix.grab_budget
                if own is not None:
                    return own
                break
        return self.search_budget if kind == "search" else self.grab_budget

    def _take(self, kind: str, name: str, budget: int, exc: type[NewznabError]) -> None:
        """Count one request against the rolling window, or raise ``exc``."""
        if getattr(self._bg, "on", False):
            budget = int(budget * 0.85)  # background work leaves the last 15 % to plays, repairs, restores, swaps
        with self._sync():
            now = self._clock()
            q = self._spent.setdefault((kind, name), collections.deque())
            while q and now - q[0] >= WINDOW_S:
                q.popleft()
            if len(q) >= budget:
                self._saw("budget")
                raise exc(f"{kind} budget spent")
            q.append(now)
            self._save_state()

    @contextlib.contextmanager
    def background(self):
        """Searches and grabs made by this thread inside use 85 % of each site's budget. Yields the set
        of what went wrong inside: "budget" (a spent search or grab budget, the reserve included) and
        "other" (a 429, a dropped site, an error)."""
        before, seen = getattr(self._bg, "on", False), getattr(self._bg, "seen", None)
        self._bg.on = True
        self._bg.seen = seen if before and seen is not None else set()
        try:
            yield self._bg.seen
        finally:
            self._bg.on, self._bg.seen = before, seen

    @contextlib.contextmanager
    def counted(self, count):
        """`count(sent)` is called for each NZB this thread downloads inside: before a site's budget is touched (it may
        raise GrabBudgetSpent; kept NZBs still come), and with True right before the request goes out."""
        self._bg.count = count
        try:
            yield
        finally:
            self._bg.count = None

    def kept(self, rel: Release) -> bool:
        """Is the release's NZB here already? Then it costs no download."""
        return self._store.has(rel.link, rel.guid)

    def _saw(self, kind: str) -> None:
        if getattr(self._bg, "on", False):
            self._bg.seen.add(kind)

    def has_room(self) -> bool:
        """False once every indexer has 15 % or less of its search or grab budget left in the window: the
        runner's look-ahead stops there. One site with room keeps it going; ``background`` keeps the
        others' last 15 % for restores and swaps."""
        with self._sync():
            now = self._clock()
            return not self.indexers or any(
                all((b := self._budget(k, ix.name)) - sum(1 for t in self._spent.get((k, ix.name), ())
                                                           if now - t < WINDOW_S) > 0.15 * b
                    for k in ("search", "grab")) for ix in self.indexers)

    def kept_json(self, name: str):
        return self._store.kept_json(name)

    def keep_json(self, name: str, obj) -> None:
        self._store.keep_json(name, obj)

    def _gate(self, name: str) -> float:
        """Refuse a dropped indexer; space requests to one indexer apart: the seconds the caller
        sleeps before its request, once it has left ``_sync`` (a sleep under the lock would hold
        up every other thread and process, whatever indexer they ask)."""
        with self._sync():
            now = self._clock()
            until = self._dropped_until.get(name)
            if until is not None:
                if now < until:
                    self._saw("other")
                    raise IndexerDropped("indexer dropped for the window")
                del self._dropped_until[name]
                self._errors[name] = 0
                self._save_state()
            last = self._last_req.get(name)
            wait = 0.0
            if self.min_interval and last is not None:
                wait = max(0.0, self.min_interval - (now - last))
            self._last_req[name] = now + wait  # the slot is taken here, so the spacing is the same
            return wait

    def back_in(self) -> float | None:
        """Seconds until the last dropped indexer may be asked again; None when none is dropped."""
        with self._sync():
            now = self._clock()
            left = [t - now for ix in self.indexers if (t := self._dropped_until.get(ix.name, now)) > now]
        return max(left, default=None)

    def _note(self, name: str, err: NewznabError | None) -> None:
        """Track consecutive errors; drop the indexer on the third, or at once on a 429.

        A failure of one item (a release whose NZB is gone, a page that is no NZB) is not
        the indexer's: it counts for nothing."""
        if err is not None:
            self._saw("other")
        with self._sync():
            if err is None:
                if self._errors.get(name):
                    self._errors[name] = 0
                    self._save_state()
                return
            if isinstance(err, (IndexerDropped, SearchBudgetSpent, GrabBudgetSpent, ItemFailed)):
                return
            if isinstance(err, RateLimited):
                # the indexer's own Retry-After, however long; without one, the window
                wait = WINDOW_S if err.retry_after is None else err.retry_after
                self._dropped_until[name] = self._clock() + wait
            else:
                self._errors[name] = self._errors.get(name, 0) + 1
                if self._errors[name] >= DROP_AFTER_ERRORS:
                    self._dropped_until[name] = self._clock() + WINDOW_S
            self._save_state()

    # -- transport
    def _get(self, ix: Indexer, params: dict, limit: int = 8 * 1024 * 1024) -> bytes:
        q = urllib.parse.urlencode({**params, "apikey": ix.apikey})
        base = ix.url.rstrip("/")
        sep = "&" if "?" in base else "?"
        return self._fetch(f"{base}{sep}{q}", limit)

    def _fetch(self, url: str, limit: int, item: bool = False) -> bytes:
        check_url(url)
        err: NewznabError | None = None
        data = b""
        opened = False
        try:
            with self._opener.open(url, timeout=self.timeout) as r:
                opened = True  # from here the site has answered: it counts the request
                data = r.read(limit + 1)
                want = r.headers.get("Content-Length")
                if want and want.isdigit() and len(data) < int(want) <= limit:
                    raise http.client.IncompleteRead(data, int(want) - len(data))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                err = RateLimited(f"indexer status 429{_limit_words(e)}", _retry_after(e.headers))
                err.counted = False
            elif item and e.code in (404, 410):
                err = ItemFailed(f"no such item (status {e.code})")
            else:
                err = NewznabError(f"indexer status {e.code}")
                err.counted = e.code < 500
        except (OSError, ValueError, http.client.HTTPException) as e:
            err = NewznabError(f"indexer unreachable: {type(e).__name__}")
            err.counted = opened or not _refused(e)  # only a connection that was never made is no download; a timeout may have reached the site
        if err is not None:
            # raised out here, not in the handler: the transport errors name the URL (the
            # key), and nothing may keep them as __context__
            raise err
        if len(data) > limit:
            err = NewznabError("response too large")
            err.final = True  # complete: the site counted it, asking again would be a second download
            raise err
        return data

    # -- search
    def search_indexer(self, ix: Indexer, *, title: str | None = None,
                       imdb_id: str | None = None, tvdb_id: str | int | None = None,
                       season: int | None = None, episode: int | None = None,
                       air_date: str | None = None, absolute: int | None = None,
                       limit: int = 100, query: str | None = None, ages: list | None = None,
                       by_season: int = 0, cat: int | str | None = None) -> list[Release]:
        """With ``ages`` only the kept answers are read (their ages go in there), the indexer is not asked.
        ``by_season``: how many episodes of this season wait (6 or more): an episode is read from the
        season's answer (one query for all of them, up to that many pages, at most SEASON_PAGES)
        while that answer is complete. ``cat``: a whole season's listings of that category (5045: 2160p)."""
        if query:  # a free-text search, no ids: what is filed under the name
            return self._read_pages(ix, {"t": "search", "limit": limit, "extended": 1, "q": query}, limit, ages)
        tv = season is not None or tvdb_id is not None or bool(air_date)
        dm = re.fullmatch(r"((?:19|20)\d{2})-(\d{2})-(\d{2})", (air_date or "").strip())
        if dm:
            # a daily show is asked by its air date the way Sonarr asks: season is the year,
            # ep is month/day
            season, episode = int(dm.group(1)), f"{dm.group(2)}/{dm.group(3)}"
            tv = True
        p: dict = {"t": "tvsearch" if tv else "movie", "limit": limit, "extended": 1}
        # A TV search asks by tvdbid like Sonarr does, by title only without one, and never
        # by imdbid: an indexer whose tv-search does not take imdbid (or q beside an id)
        # can treat it as one more filter and return nothing (homelab-dr 0192: q+imdbid+tvdbid
        # found 0/7 episodes, tvdbid+season+ep 7/7).
        # A movie asks by imdbid alone when it has one, for the same reason: on the live
        # indexer q+imdbid returned 0 where imdbid alone returned 53-85 releases (e2e 0442).
        if title and not (tv and tvdb_id) and not (imdb_id and not tv):
            p["q"] = title
        if imdb_id and not tv:
            p["imdbid"] = str(imdb_id).lower().removeprefix("tt")
        if tvdb_id:
            p["tvdbid"] = str(tvdb_id)
        if season is not None:
            p["season"] = season
        if episode is not None:
            p["ep"] = episode
        if cat:
            return self._read_pages(ix, {**p, "cat": cat}, limit, ages, [], SEASON_PAGES)
        out = None
        if by_season and tvdb_id and season is not None and episode is not None and not dm and absolute is None:
            done: list = []
            whole = self._read_pages(ix, {k: p[k] for k in ("t", "limit", "extended", "tvdbid", "season")},
                                     limit, ages, done, min(SEASON_PAGES, int(by_season)), int(by_season))
            if done and done[-1]:  # an incomplete answer may lack the episode: asked on its own
                out = [r for r in whole if _in_episode(r, int(season), int(episode))]
        if out is None:
            out = self._read_pages(ix, p, limit, ages)
        if not out and imdb_id and not tv and title:
            # imdbid alone found nothing (an indexer that does not know the id): ask by
            # title once, as the search did before 0442
            p = {k: v for k, v in p.items() if k not in ("imdbid", "offset")}
            p["q"] = title
            out = self._read_pages(ix, p, limit, ages)
        elif not out and tv and tvdb_id and title and season is not None and episode is not None:
            # tvdbid+season+ep found nothing (an indexer that does not know the id, or maps
            # the episode another way): ask by title once, the episode twin of the movie
            # fallback above. Costs one search only when the first returned nothing. A title
            # search can find a same-named show, so what it finds is marked: it may be the
            # exact NZB (which the byte compare proves), never a restore path or a twin.
            p = {k: v for k, v in p.items() if k not in ("tvdbid", "offset")}
            p["q"] = title
            if dm:
                p["q"] = f"{title} {dm.group(1)} {dm.group(2)} {dm.group(3)}"
            out = [replace(r, fallback=True) for r in self._read_pages(ix, p, limit, ages)]
        if not out and tv and title and absolute is not None:
            # an anime is released by absolute number ("Title - 123"), which tvsearch does not
            # take: ask by title and number the way Sonarr's anime search does. Not marked as
            # the title fallback: the caller keeps only a listing whose title AND number are the
            # row's (``title_matches`` with the absolute number), as an anime has no other id.
            # Marked ``no_id``: its "S01E05" form is held to the same rule (``strict``).
            p = {"t": "search", "limit": limit, "extended": 1, "q": f"{title} {int(absolute):02d}"}
            out = [replace(r, no_id=True) for r in self._read_pages(ix, p, limit, ages)]
        return out

    def _saved(self, ix: Indexer, path: str, limit: int) -> tuple[float, list[Release], bool, int, int | None] | None:
        """(age, releases, complete) of the answer kept at ``path``, None when there is none to use."""
        raw = self._store._read(path)
        if raw is None:
            return None
        try:
            then, *pages = json.loads(raw.replace(_KEY_MARK, ix.apikey.encode()))
            age = self._wall() - then
            if 0 <= age < SEARCH_SAVED_S:
                got = [self._parse_page(ix, page.encode()) for page in pages]
                total = _total(pages[0].encode()) if got else None
                return (age, [r for g, _ in got for r in g],
                        bool(got) and _is_complete(total, sum(n for _, n in got), got[-1][1], limit, len(got)), len(got), total)
        except (ValueError, TypeError, NewznabError):
            pass  # not readable: ask the indexer
        return None

    def _read_pages(self, ix: Indexer, p: dict, limit: int, ages: list | None = None,
                    done: list | None = None, maxp: int = SEARCH_PAGES, waiting: int = 0,
                    _held: bool = False) -> list[Release]:
        """Read up to SEARCH_PAGES pages of one query; each page spends one search. A query
        answered in full within SEARCH_KEEP_S is not asked again. ``ages``: see ``search_indexer``.
        ``done`` gets True when the answer is complete (its last page was short), else False; an
        incomplete answer read with fewer than ``maxp`` pages is asked again (once: it is then kept
        with ``maxp`` pages, and reused as incomplete). ``waiting``: the episodes that wait for this
        season answer: when the site's total says the pages needed are over ``maxp`` or not fewer than
        that, only page 1 is read and the answer stays incomplete (not asked again while kept). A season
        question's complete answer is kept even when empty; one question at a time per query."""
        out: list[Release] = []
        pages: list[bytes] = []
        key = (ix, *sorted((k, str(v)) for k, v in p.items() if k != "offset"))
        if done is not None and ages is None and not _held:
            with self._lock:
                lk = self._season_locks.setdefault(key, threading.Lock())
            with lk:  # the second thread finds the first one's answer kept
                return self._read_pages(ix, p, limit, ages, done, maxp, waiting, True)
        with self._lock:
            kept = self._answers.get(key)
            if kept and self._clock() - kept[0] < SEARCH_KEEP_S and (
                    ages is not None or kept[2] or kept[3] >= maxp or done is None
                    or _too_big(kept[4], limit, maxp, waiting)):
                self._answers.move_to_end(key)
                if ages is not None:
                    ages.append(self._clock() - kept[0])
                if done is not None:
                    done.append(kept[2])
                return list(kept[1])
        path = None
        if self._store.dir:
            q = urllib.parse.urlencode(key[1:])
            path = os.path.join(self._store.dir, hashlib.sha256(f"search|{ix.url}|{q}".encode()).hexdigest() + _SEARCH_END)
            saved = self._saved(ix, path, limit)
            if saved and (ages is not None or saved[0] < SEARCH_KEEP_S) and (
                    ages is not None or saved[2] or saved[3] >= maxp or done is None
                    or _too_big(saved[4], limit, maxp, waiting)):
                if ages is not None:
                    ages.append(saved[0])
                if done is not None:
                    done.append(saved[2])
                return saved[1]
        if ages is not None:
            return out
        complete, read, total = False, 0, None
        for page in range(maxp):
            if page:
                p["offset"] = page * limit
            else:
                p.pop("offset", None)
            try:
                with self._sync():
                    wait = self._gate(ix.name)
                    self._take("search", ix.name, self._budget("search", ix.name), SearchBudgetSpent)
                    self.searches += 1
            except (SearchBudgetSpent, IndexerDropped, RateLimited):
                if page and not getattr(self._bg, "on", False):  # a later page refused keeps the releases
                    return out  # already read; background work raises instead (the site counts as failed, unsure)
                raise
            if wait:
                self._sleep(wait)
            try:
                raw = self._get(ix, p)
                got, sent = self._parse_page(ix, raw)
            except NewznabError as e:
                self._note(ix.name, e)
                if page:  # a later page failing keeps the releases already read
                    return out
                raise
            self._note(ix.name, None)
            out.extend(got)
            pages.append(raw)
            read += sent
            if not page:
                total = _total(raw)
            if total is not None and read >= total and not (page == 0 and total == limit == sent):
                complete = True
                break
            if sent < limit:  # a short page is the last one; an item that cannot be used still fills it
                complete = total is None  # a site that sends fewer than we ask for has not sent it all
                break
            if not page and waiting and _too_big(total, limit, maxp, waiting):
                break
        if not out and not (complete and done is not None and total == 0):  # nothing found may be the site's hiccup: a repair minutes later asks again
            return out
        with self._lock:
            self._answers.pop(key, None)
            self._answers[key] = (self._clock(), tuple(out), complete, len(pages), total)
            while len(self._answers) > _SEARCHES_KEPT:
                self._answers.popitem(last=False)
        if done is not None:
            done.append(complete)
        # a link that does not hold our key as it is holds another secret, or ours escaped: not saved
        if path and ix.apikey.isalnum() and all(ix.apikey in r.link for r in out):
            with contextlib.suppress(OSError, UnicodeDecodeError):
                os.makedirs(self._store.dir, mode=0o700, exist_ok=True)
                self._store._write(path, json.dumps([self._wall(), *(x.decode() for x in pages)]).encode()
                                   .replace(ix.apikey.encode(), _KEY_MARK))
        return out

    def search(self, *, enough=None, fresh: bool = False, **kw) -> SearchResult:
        """Search the indexers in NEWZNAB_INDEXERS order: the first is primary, the rest backup.

        The answers kept on disk come first: when they alone are ``enough``, no indexer is asked
        (``.saved`` is true when one is older than SEARCH_KEEP_S; ``fresh`` leaves those out).

        A backup is asked only while ``enough(releases so far)`` is false (default: at least
        one release), so one that was not asked is no failure. Pass ``lambda r: False`` to ask all.

        An indexer that fails (or is dropped, or has spent its budget) is skipped and
        the result says so: ``.partial`` is true and ``.failed`` counts them. A partial
        result may lack releases, so "nothing found" in it never means "nothing exists".
        Raises NewznabError when there are no indexers or every one failed.
        """
        if not self.indexers:
            raise NewznabError("no indexers configured")
        out = SearchResult()
        waiting = 0  # failed only because it is dropped, out of budget or rate limited
        enough = enough or bool
        if not fresh:
            ages: list[float] = []
            local = SearchResult()
            for n, ix in enumerate(self.indexers, 1):
                local.extend(self.search_indexer(ix, ages=ages, **kw))
                if local and enough(local):
                    local.total = n
                    local.saved = max(ages) >= SEARCH_KEEP_S
                    return local
        asked = 0
        for n, ix in enumerate(self.indexers, 1):
            if asked and enough(out):
                break
            asked += 1
            try:
                out.extend(self.search_indexer(ix, **kw))
            except (IndexerDropped, SearchBudgetSpent, RateLimited) as e:
                out.failed += 1
                waiting += 1
                self._skipped(n, e)
            except NewznabError as e:
                out.failed += 1
                self._skipped(n, e)
            else:
                self._said.pop(n, None)
        out.total = asked
        if out.failed == out.total:
            if waiting == out.total:
                raise IndexersUnavailable("every indexer is dropped, out of budget or rate limited")
            raise NewznabError("all indexers failed")
        return out

    def search_name(self, name: str, enough=None) -> SearchResult:
        """Search the indexers for the text ``name`` (a release name); ``enough`` as in ``search``.
        Same failure rules as ``search``."""
        return self.search(query=name, enough=enough)

    def _skipped(self, n: int, e: NewznabError) -> None:
        """Log an indexer a search skipped, once until its reason changes or it answers again.
        It is named by its place in NEWZNAB_INDEXERS, never by its name."""
        why = type(e).__name__
        if self._said.get(n) != why:
            self._said[n] = why
            log.warning("indexer %d of %d skipped: %s (%s); searches are partial until it answers",
                        n, len(self.indexers), why, e)

    def _parse(self, ix: Indexer, raw: bytes) -> list[Release]:
        return self._parse_page(ix, raw)[0]

    def _parse_page(self, ix: Indexer, raw: bytes) -> tuple[list[Release], int]:
        """The usable releases of one page, and how many items the indexer sent in it."""
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            root = None
        if root is None:
            self._unreadable("feed-not-xml", raw)
            raise NewznabError("indexer sent bad xml")
        if root.tag == "error":
            err = _error_for(root.get("code", ""))
            if isinstance(err, ItemFailed):  # a search is not about one item
                err = NewznabError("indexer error 300")
            raise err
        out, items = [], 0
        for it in root.iter("item"):
            items += 1
            try:
                rel = self._item(ix, it)
            except (ValueError, TypeError, AttributeError):
                continue  # one bad item does not spoil the rest
            if rel is not None:
                out.append(rel)
        if items and not out:  # a feed with items and not one of them usable: the format moved
            self._unreadable("feed-items-unreadable", raw)
        return out, items

    def _unreadable(self, signal: str, raw: bytes) -> None:
        if self._on_unreadable is None:
            return
        try:
            self._on_unreadable(signal, raw)
        except Exception:  # a report must never fail a search
            pass

    @staticmethod
    def _item(ix: Indexer, it) -> Release | None:
        title = (it.findtext("title") or "").strip()
        if not title:
            return None
        guid = (it.findtext("guid") or "").strip()
        size = 0
        link = (it.findtext("link") or "").strip()
        enc = it.find("enclosure")
        if enc is not None:
            link = enc.get("url") or link
            size = int(enc.get("length") or 0)
        said: dict = {}
        password = None
        posted = None
        for a in it:
            if a.tag.endswith("}attr"):
                if a.get("name") == "size":
                    size = int(a.get("value") or size)
                elif a.get("name") == "guid" and not guid:
                    guid = a.get("value") or ""
                elif a.get("name") == "password":
                    v = (a.get("value") or "").strip()
                    password = int(v) if v.isdigit() else None
                elif a.get("name") == "usenetdate":
                    posted = _posted(a.get("value"))
                elif a.get("name") in _SAID:
                    said[a.get("name")] = _said_int(a.get("name"), a.get("value"))
        # the link holds the API key: it is never a fallback for the guid
        return Release(title, guid, size, ix.name, parse_resolution(title), link,
                       tvdbid=said.get("tvdbid"), season=said.get("season"),
                       episode=said.get("episode"), password=password, imdb=said.get("imdb"), usenetdate=posted)

    # -- fetch
    def _from_archive(self, rel: Release, urgent: bool) -> bytes | None:
        """The bytes of the archived NZB of this very upload (no request), None when the archive holds none. While the index is
        being built, or an archived file can't be read, a background fetch waits (unsure, tried again), a viewer's goes on to the site."""
        idx = self.archive_index
        if idx is None:
            return None
        if not idx.ready.is_set():
            if urgent:
                return None
            self._saw("budget")
            raise NzbWait("the archive index is being built")
        what, path = idx.find(rel.title, rel.size, rel.usenetdate, strict=urgent)
        if what == "unsure":
            if urgent:
                return None
            self._saw("budget")
            raise NzbWait("an archived NZB of this name cannot be read: not fetched again")
        if what == "miss":
            return None
        try:
            return read_archived(path)
        except (OSError, NewznabError):
            if urgent:
                return None
            self._saw("budget")
            raise NzbWait("the archived NZB of this upload cannot be read: not fetched again") from None

    def attach_archive(self, folder: str) -> None:
        """Index the service's own NZB archive (in a thread): a listing whose upload is archived is not fetched again."""
        from . import nzbarchive
        self.archive_index = nzbarchive.ArchiveIndex(folder)

    def fetch_nzb(self, rel: Release) -> bytes:
        """The NZB of a release as raw XML bytes, downloaded only when it is not kept yet."""
        if not rel.link:
            raise NewznabError("release has no link")
        if self.is_bad(rel):
            raise BadRelease("this release had no NZB before")
        urgent = not getattr(self._bg, "on", False)  # not background work: a play, a repair, a restore
        got = None if self._store.has(rel.link, rel.guid) else self._from_archive(rel, urgent)
        if got is not None:
            return got
        try:
            return self._store.fetch(rel.link, rel.guid, lambda: self._download_nzb(rel), gated=True, urgent=urgent)
        except NzbWait:
            self._saw("budget")  # this NZB only: the look-ahead goes on with the other files
            raise

    def _download_nzb(self, rel: Release) -> bytes:
        if self._store.dir:
            self._store.check()  # before a budget unit is spent on a request that will not go out
        if count := getattr(self._bg, "count", None):
            count(False)
        with self._sync():
            wait = self._gate(rel.indexer)
            self._take("grab", rel.indexer, self._budget("grab", rel.indexer), GrabBudgetSpent)
            now = self._clock()
            if self.grab_interval and self._last_grab is not None:
                wait = max(wait, self.grab_interval - (now - self._last_grab))
            self._last_grab = now + wait
            self.grabs += 1
        if wait:
            self._sleep(wait)
        if self._store.dir:
            self._store.sending()
        if count:
            count(True)
        try:
            raw = self._fetch(rel.link, NZB_MAX, item=True)
            if raw[:2] == b"\x1f\x8b":
                raw = _gunzip_capped(raw, NZB_MAX)
            if b"<nzb" not in raw[:2048]:
                err = _not_nzb(raw)
                if b"<nzb" in raw or raw[:2] == b"PK":
                    err.final = True  # an NZB that arrived behind a long comment, or zipped: the site counted it
                raise err
        except NewznabError as e:
            self._note(rel.indexer, e)
            if isinstance(e, NotNzb):
                if self._indexer_wide(rel):
                    raise IndexerDropped("indexer answers without an NZB for many releases") from None
            elif isinstance(e, ItemFailed):
                self._mark_bad(rel)
            raise
        self._note(rel.indexer, None)  # a success only once the bytes are an NZB
        self._run_bad.pop(rel.indexer, None)
        self._clear_bad(rel)
        return raw

    def fetch_nzb_ids(self, rel: Release) -> tuple[frozenset, bytes]:
        """Message-ids and bytes of a release's NZB. A link is grabbed once while it is
        in the client's small cache; the bytes come back with the ids on every hit."""
        with self._lock:
            hit = self._cache.get(rel.link)
            if hit is not None:
                self._cache.move_to_end(rel.link)
                return hit
        raw = self.fetch_nzb(rel)
        try:
            ids = nzb_segment_ids(raw)
        except ET.ParseError:
            ids = None
        if ids is None:
            raise NewznabError("bad nzb xml")
        with self._lock:
            old = self._cache.pop(rel.link, None)
            if old is not None:  # another thread stored this link meanwhile: its bytes count once
                self._cache_bytes -= len(old[1])
            self._cache[rel.link] = (ids, raw)
            self._cache_bytes += len(raw)
            while self._cache and (len(self._cache) > _CACHE_ENTRIES
                                   or self._cache_bytes > _CACHE_BYTES):
                _, (_, old) = self._cache.popitem(last=False)
                self._cache_bytes -= len(old)
        return ids, raw

    def fetch_ids(self, rel: Release) -> frozenset:
        """Message-ids of a release's NZB. Each link is grabbed once per client."""
        return self.fetch_nzb_ids(rel)[0]

    def take_raw(self, rel: Release) -> bytes | None:
        """The NZB bytes of a release ``fetch_ids`` has grabbed and still holds, else None."""
        with self._lock:
            hit = self._cache.get(rel.link)
        return hit[1] if hit else None


def _error_for(code: str) -> NewznabError:
    """The exception for a newznab ``<error code=...>`` answer: a limit code is a
    RateLimited (the indexer is left alone), any other counts as one error."""
    if code in _LIMIT_CODES:
        err = RateLimited(f"indexer error {code}")
        err.counted = False  # a limit answer inside a 200 is no download
        return err
    if code == "300":  # no such item
        return ItemFailed("no such item")
    return NewznabError(f"indexer error {code}")


def _not_nzb(raw: bytes) -> NewznabError:
    """Why bytes that should be an NZB are not: an indexer's error page or something else."""
    code = None
    if b"<error" in raw[:2048]:
        try:
            root = ET.fromstring(raw)
            code = root.get("code", "") if root.tag == "error" else None
        except ET.ParseError:
            code = None
    return NotNzb("not an nzb") if code is None else _error_for(code)


def _gunzip_capped(raw: bytes, limit: int) -> bytes:
    """Decompress gzip, refusing to produce more than ``limit`` bytes."""
    d = zlib.decompressobj(31)
    out, total = [], 0
    bad = False
    try:
        data = raw
        while data:
            chunk = d.decompress(data, limit + 1 - total)
            total += len(chunk)
            if total > limit:
                err = NewznabError("nzb too large")
                err.final = True  # a complete answer: the site counted it
                raise err
            out.append(chunk)
            data = d.unconsumed_tail
        bad = not d.eof
    except zlib.error:
        bad = True
    if bad:
        err = NewznabError("bad gzip")
        err.final = True  # it arrived whole enough to be gzip: no second download
        raise err
    return b"".join(out)


def norm_id(mid: str) -> str:
    """A message-id as compared: no white space, no ``<>``. Case is kept (it is significant)."""
    return mid.strip().strip("<>").strip()


def nzb_segment_ids(nzb_bytes: bytes) -> frozenset[str]:
    """The set of message-ids in an NZB, normalised with ``norm_id``."""
    ids = set()
    for _, el in ET.iterparse(io.BytesIO(nzb_bytes), events=("end",)):
        if el.tag.rsplit("}", 1)[-1] == "segment":
            t = norm_id(el.text or "")
            if t:
                ids.add(t)
            el.clear()
    return frozenset(ids)


def _subject_name(subject: str) -> str:
    """The file name in an NZB file's subject: the quoted one, else the subject without its
    yEnc part counter ("(1/40)", "[01/40]") and the word yEnc."""
    m = re.search(r'"([^"]+)"', subject)
    if m:
        return m.group(1)
    return re.sub(r"\(\d+/\d+\)|\[\d+/\d+\]|\byenc\b", " ", subject, flags=re.I)


_SAMPLE = re.compile(r"(?<![a-z0-9])sample(?![a-z0-9])")


def nzb_named_resolution(raw: bytes) -> int:
    """The resolution an NZB's names say: its head's name and its files' subjects (par2s and
    samples aside), when each of them that says one says the same; 0 when none says one, they
    disagree, or the bytes are no NZB. Obfuscated names say nothing."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return 0
    ns = root.tag[1:].split("}", 1)[0] if root.tag.startswith("{") else ""
    q = (lambda t: f"{{{ns}}}{t}") if ns else (lambda t: t)
    names = [m.text or "" for h in root.findall(q("head")) for m in h.findall(q("meta"))
             if (m.get("type") or "").lower() == "name"]
    for f in root.findall(q("file")):
        n = _subject_name(f.get("subject") or "")
        if ".par2" not in n.lower() and not _SAMPLE.search(n.lower()):
            names.append(n)
    said = {r for r in map(parse_resolution, names) if r}
    return said.pop() if len(said) == 1 else 0


def _same_key(subject: str) -> str:
    return _title_key(re.sub(r"\.(?:mkv|mp4|avi|m4v|ts|rar|r\d\d|par2|nfo|sfv|\d{3})\b", " ",
                             _subject_name(subject).lower()))


def episode_nzb(raw: bytes, season: int | None, episode: int | None, *, local_name: str | None = None,
                air_date: str | None = None, absolute: int | None = None,
                alt_numbers=(), span: int = 0) -> bytes | None:
    """The NZB of one episode taken out of a season pack's NZB: only the ``file`` entries
    (its media, or RAR volumes, and their par2) that name the episode, as a smaller NZB of its
    own. Files are chosen by ``local_name`` (the local file's release name) first, else by
    the episode's season and episode number, air date or absolute number. By number, a file
    must hold the episode and the ``span`` after it, no fewer and no more (``_holds``): a
    two-episode row takes no single-episode file, and one episode no two-episode file. None
    when no non-par2 file names it. The NZB is never changed otherwise: the message-ids are
    the pack's own, so the byte compare after import still proves it."""
    span = int(span or 0)
    root = ET.fromstring(raw)
    ns = root.tag[1:].split("}", 1)[0] if root.tag.startswith("{") else ""
    q = (lambda t: f"{{{ns}}}{t}") if ns else (lambda t: t)
    files = [f for f in root if f.tag == q("file")]
    keys = [_same_key(f.get("subject") or "") for f in files]
    names = [_subject_name(f.get("subject") or "") for f in files]
    # the names with "." and "_" as spaces, but a "." between two digits kept ("05.5" is a recap)
    dashed = [" " + re.sub(r"\s+", " ", re.sub(r"_|(?<![0-9])\.|\.(?![0-9])", " ",
                                              _subject_name(f.get("subject") or "").lower())) + " "
              for f in files]

    def pick(test, source=None, holds=None) -> list:
        # a sample of the episode is another file, never the episode
        return [f for f, k, d, n in zip(files, keys, dashed, names)
                if not _SAMPLE.search(k) and test(d if source == "dashed" else k)
                and (holds is None or holds(n))]

    chosen: list = []
    stem = _title_key(re.sub(r"\.(?:mkv|mp4|avi|m4v|ts|mov|wmv|mpe?g|webm)$", "", local_name or "",
                             flags=re.I)) if local_name else ""
    if stem:
        chosen = pick(lambda k: f" {stem} " in f" {k} ")
    if not any(".par2" not in (f.get("subject") or "").lower() for f in chosen):
        nums = []
        if season is not None and episode is not None:
            nums.append((season, episode))
        nums += list(alt_numbers)
        pats = [(re.compile(rf"(?<![0-9a-z])(?:s0*{int(sn)} ?e0*{int(ep)}|{int(sn)}x0*{int(ep)})(?![0-9])"),
                 None, lambda n, sn=sn, ep=ep: _holds(_ep_prefix(sn, ep), n, int(ep), span))
                for sn, ep in nums]
        dm = re.fullmatch(r"((?:19|20)\d{2})-(\d{2})-(\d{2})", (air_date or "").strip())
        if dm:
            pats.append((re.compile(rf"(?<![0-9]){dm.group(1)} 0*{int(dm.group(2))} 0*{int(dm.group(3))}(?![0-9])"),
                         None, None))
        if absolute is not None:
            # in the file's own name: "Title - 123", or "E123" / "Episode 123"; never the
            # "Title - 123.5" recap after it
            pats.append((re.compile(
                rf"(?:(?<![0-9a-z])(?:e|ep|episode )|(?<=\s-\s))0*{int(absolute)}(?:v\d)?"
                rf"(?![0-9a-z])(?!\.[0-9](?![0-9a-z]))"), "dashed",
                lambda n: _holds(_abs_prefix(absolute), n, int(absolute), span)))
        chosen = []
        for pat, source, holds in pats:
            chosen = pick(lambda k, pat=pat: pat.search(k) is not None, source, holds)
            if any(".par2" not in (f.get("subject") or "").lower() for f in chosen):
                break
    if not any(".par2" not in (f.get("subject") or "").lower() for f in chosen):
        return None
    for f in list(root):
        if f.tag == q("file") and not any(f is c for c in chosen):
            root.remove(f)
    if ns:
        ET.register_namespace("", ns)
    return (b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE nzb PUBLIC "-//newzBin//DTD NZB 1.1//EN" '
            b'"http://www.newzbin.com/DTD/nzb/nzb-1.1.dtd">\n' + ET.tostring(root, encoding="unicode").encode("utf-8"))


def _posted(value) -> float | None:
    """A listing's ``usenetdate`` (RFC 822, ISO or epoch seconds) as epoch seconds, None when unreadable."""
    v = (value or "").strip()
    try:
        if v.isdigit():
            return float(v)
        import email.utils
        return email.utils.parsedate_to_datetime(v).timestamp()
    except (TypeError, ValueError, IndexError, OverflowError):
        try:
            return datetime.datetime.fromisoformat(v).timestamp()
        except ValueError:
            return None


def safe_name(name: str) -> str:
    n = re.sub(r"[^A-Za-z0-9._\-]+", "_", name).strip("._") or "release"
    return n[:150]


ARCHIVE_LOCK = threading.RLock()  # archive_nzb and the orphan cleanup's NZB removal
_ARCHIVE_USED: dict = {}  # path -> monotonic time archive_nzb last handed it out
ARCHIVE_RECENT = 3600.0  # a path handed out this recently is named by a row about to be written


def archived_recently(path: str, now=None) -> bool:
    """True when archive_nzb returned `path` within ARCHIVE_RECENT: a row may be about to name
    it, so it is not removed as an orphan's. Call with ARCHIVE_LOCK held."""
    t = _ARCHIVE_USED.get(os.path.normpath(path))
    return t is not None and (time.monotonic() if now is None else now) - t < ARCHIVE_RECENT


def archive_nzb(nzb_bytes: bytes, archive_dir: str, release_name: str) -> str:
    with ARCHIVE_LOCK:
        path = _archive_nzb(nzb_bytes, archive_dir, release_name)
        from . import nzbarchive
        nzbarchive.note(archive_dir, path, nzb_bytes)  # the index of the archive knows it at once
        t = time.monotonic()
        for k in [k for k, v in _ARCHIVE_USED.items() if t - v >= ARCHIVE_RECENT]:
            del _ARCHIVE_USED[k]
        _ARCHIVE_USED[os.path.normpath(path)] = t
        return path


def _archive_nzb(nzb_bytes: bytes, archive_dir: str, release_name: str) -> str:
    """Store the NZB gzipped as ``<name>.<sha256>.nzb.gz``. Returns the path.

    The sha256 is of the raw NZB bytes. The temp file has a unique name, the
    write is fsynced, and so is the directory after the rename.
    """
    sha = hashlib.sha256(nzb_bytes).hexdigest()
    os.makedirs(archive_dir, exist_ok=True)
    path = os.path.join(archive_dir, f"{safe_name(release_name)}.{sha}.nzb.gz")
    if os.path.exists(path):
        return path
    tmp = os.path.join(archive_dir, f".{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
                gz.write(nzb_bytes)
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    dfd = os.open(archive_dir, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    return path


def read_archived(path: str) -> bytes:
    try:
        with gzip.open(path, "rb") if path.endswith(".gz") else open(path, "rb") as f:
            return f.read()
    except (EOFError, zlib.error):
        raise NewznabError("bad archived nzb") from None
