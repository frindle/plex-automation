"""Hot-set rules: which Plex files must be whole (fully local) right now.

Pure functions, no I/O. Everything is passed in as arguments.
See tiering/OFFLOAD_DESIGN.md, "Rules for what stays whole".

Inputs are plain dicts shaped like Plex's JSON. Extra keys used here:
  items[]: "section" (library section title), "videoResolution" and
           "bitrate" (kbps, optional).
  plays[]: "ratingKey", "viewedAt". In-progress items can be passed as
           plays with their lastViewedAt as viewedAt.
  sessions[], on_deck[]: "ratingKey" (activity is taken at `now`).
  synced_rks: a set of ratingKeys (activity at `now`) or a dict
              {ratingKey: ts} (activity at ts).
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass

DAY = 86400.0
FOREVER = float("inf")

# Tie-break when two rules give the same expiry: earlier wins.
_PRECEDENCE = ("section", "4k-line", "bitrate", "session", "on-deck", "synced",
               "played", "next-eps", "season", "next-season", "new")
_RANK = {r: i for i, r in enumerate(_PRECEDENCE)}
AHEAD = 5  # episodes after a watched one that are fetched first, in order, across the end of a season
# promote order (lower first): a live session, the next AHEAD episodes, whatever else is wanted, the rest of the
# season, the next season (only once the viewer is within near_end_eps of the end of this one)
_PRIO = {"session": 0, "next-eps": 1, "season": 3, "next-season": 4}


@dataclass(frozen=True)
class Cfg:
    new_days: int = 30
    idle_days: int = 182  # half a year after the last play by any account
    near_end_eps: int = 3
    keep_4k: bool = False
    max_stream_kbps: int = 0
    never_sections: tuple = ("Adult",)


@dataclass(frozen=True)
class Action:
    kind: str  # "promote" | "demote"
    rating_key: str
    reason: str
    priority: int  # 0 = now (live session)
    seq: int = 0  # the place among the next episodes


def _rk(v):
    return None if v is None else str(v)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _is_4k(item) -> bool:
    return str(item.get("videoResolution") or "").strip().lower() in ("4k", "2160")


def _play_order(items) -> dict:
    """{show: [(season, index, ratingKey)] in play order}: specials (season 0) are left out."""
    out: dict = {}
    for i in items:
        sn, ix, show = _num(i.get("parentIndex")), _num(i.get("index")), _rk(i.get("grandparentRatingKey"))
        if i.get("type") == "episode" and show is not None and sn and sn > 0 and ix is not None:
            out.setdefault(show, []).append((sn, ix, _rk(i["ratingKey"])))
    for v in out.values():
        v.sort()
    return out


def _after(order, it, n=AHEAD) -> list:
    sn, ix, show = _num(it.get("parentIndex")), _num(it.get("index")), _rk(it.get("grandparentRatingKey"))
    if not sn or sn <= 0 or ix is None or show not in order:
        return []  # a special, or nothing to order by
    eps = order[show]
    k = bisect.bisect_right(eps, (sn, ix, chr(0x10FFFF)))
    return [e[2] for e in eps[k:k + n]]


def next_episodes(items, rk, n=AHEAD):
    """The ratingKeys of the n episodes that follow episode `rk` of its show, in play order: season by season
    (a season that is missing is passed over), index by index; specials are neither counted nor followed."""
    me = next((i for i in items if _rk(i.get("ratingKey")) == _rk(rk)), None)
    return _after(_play_order(items), me, n) if me and me.get("type") == "episode" else []


def desired_whole(items, plays, sessions, on_deck, synced_rks, now, cfg=Cfg()):
    by_rk = {}
    seasons = {}  # (show, season_no) -> [episode items]
    for it in items:
        rk = _rk(it.get("ratingKey"))
        if rk is None:
            continue
        by_rk[rk] = it
        if it.get("type") == "episode":
            show, sn = _rk(it.get("grandparentRatingKey")), _num(it.get("parentIndex"))
            if show is not None and sn is not None:
                seasons.setdefault((show, int(sn)), []).append(it)

    order = _play_order(items)
    cands: dict[str, list] = {}

    def add(rk, reason, until):
        cands.setdefault(rk, []).append((until, reason))

    never = {s.strip().lower() for s in cfg.never_sections}
    idle = cfg.idle_days * DAY

    for rk, it in by_rk.items():
        sec = str(it.get("section") or it.get("librarySectionTitle") or "")
        if sec.strip().lower() in never:
            add(rk, "section", FOREVER)
        if cfg.keep_4k and _is_4k(it):
            add(rk, "4k-line", FOREVER)
        br = _num(it.get("bitrate"))
        if cfg.max_stream_kbps > 0 and br is not None and br > cfg.max_stream_kbps:
            add(rk, "bitrate", FOREVER)
        added = _num(it.get("addedAt"))
        if added is not None:
            add(rk, "new", added + cfg.new_days * DAY)

    # activity: (rk, ts, reason)
    activity = []
    for p in plays:
        ts = _num(p.get("viewedAt"))
        if ts is not None:
            activity.append((_rk(p.get("ratingKey")), ts, "played"))
    for s in sessions:
        activity.append((_rk(s.get("ratingKey")), now, "session"))
    for d in on_deck:
        activity.append((_rk(d.get("ratingKey")), now, "on-deck"))
    if isinstance(synced_rks, dict):
        for rk, ts in synced_rks.items():
            ts = _num(ts)
            activity.append((_rk(rk), now if ts is None else ts, "synced"))
    else:
        for rk in synced_rks:
            activity.append((_rk(rk), now, "synced"))

    for rk, ts, reason in activity:
        it = by_rk.get(rk)
        if it is None:
            continue
        until = ts + idle
        if reason == "on-deck" and it.get("type") == "episode":
            reason = "on-deck:0"  # the episode that plays next goes before its own followers (next-eps:1...)
        add(rk, reason, until)
        if it.get("type") != "episode":
            continue
        show, sn = _rk(it.get("grandparentRatingKey")), _num(it.get("parentIndex"))
        if show is None or sn is None:
            continue
        sn = int(sn)
        for k, nxt in enumerate(_after(order, it), 1):
            add(nxt, f"next-eps:{k}", until)
        for ep in seasons.get((show, sn), ()):
            add(_rk(ep["ratingKey"]), "season", until)
        idx = _num(it.get("index"))
        if sn == 0 or idx is None:
            continue  # specials never pull in a next season
        top = max((i for i in (_num(e.get("index")) for e in seasons[(show, sn)])
                   if i is not None), default=None)
        if top is not None and idx > top - cfg.near_end_eps:
            for ep in seasons.get((show, sn + 1), ()):
                add(_rk(ep["ratingKey"]), "next-season", until)

    out = {}
    for rk, cs in cands.items():
        until, reason = max(cs, key=lambda c: (c[0], -_RANK[c[1].split(":")[0]]))
        if until > now:
            out[rk] = (reason, until)
    return out


def with_imports(items, imported):
    """Items with ``addedAt`` raised to the arr's import time of their file. ``imported`` is
    {ratingKey: ts}. Plex keeps a ratingKey and its addedAt when the arr replaces the file
    (an upgrade, a restore re-import), so the new-import protection keys on the file's import
    instead: the later of the two."""
    out = []
    for it in items:
        ts = _num(imported.get(_rk(it.get("ratingKey"))))
        cur = _num(it.get("addedAt"))
        if ts is not None and (cur is None or ts > cur):
            it = {**it, "addedAt": ts}
        out.append(it)
    return out


def share_file(desired, groups):
    """Items that share one file (two Plex items on a path, or the episodes of a multi-episode
    file) are one file to the tier: whatever protects one protects all. `groups` is a list
    of sets of ratingKeys. Groups that overlap (items 1:[f1], 2:[f1,f2], 3:[f2]) are one
    chain, so protection travels along it; each member takes the chain's latest expiry (and
    its reason)."""
    parent = {}

    def find(k):
        while parent.setdefault(k, k) != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for g in groups:
        ks = [str(k) for k in g]
        for k in ks[1:]:
            parent[find(k)] = find(ks[0])
    comps = {}
    for k in list(parent):
        comps.setdefault(find(k), []).append(k)
    out = dict(desired)
    for ks in comps.values():
        have = [(desired[k][1], k) for k in ks if k in desired]
        if not have:
            continue
        _until, best = max(have)
        for k in ks:
            out[k] = desired[best]
    return out


def plan_actions(desired, offloaded_rks, whole_rks, now):
    """Promote offloaded items that are desired; demote eligible whole items
    that are not. `whole_rks` holds only offload-eligible whole items."""
    acts = []
    for rk in {_rk(r) for r in offloaded_rks}:
        if rk in desired:
            reason = desired[rk][0]
            acts.append(Action("promote", rk, reason, 1 if reason == "on-deck:0" else _PRIO.get(reason.split(":")[0], 2),
                               int(reason.split(":")[1]) if ":" in reason else 0))
    for rk in {_rk(r) for r in whole_rks}:
        if rk not in desired:
            acts.append(Action("demote", rk, "idle", 5))
    acts.sort(key=lambda a: (a.priority, a.seq, a.rating_key))
    return acts
