"""Builds the qualify callable from the environment.

The runner's default TIERING_QUALIFY_FACTORY points at `qualify_from_env`.
The intake modules are imported inside the function, so the runner and its
tests import without them.

Environment (all read by the client constructors, none logged):
  NNTP_PRIMARY_* and NNTP_SECONDARY_*   both providers are required, unless
  TIERING_SINGLE_PROVIDER=1             accepts the primary alone: every STAT then runs on it
                                        only (a first test, or until a second provider is set up)
  NEWZNAB_INDEXERS                      JSON list of indexers
  ALTMOUNT_URL, ALTMOUNT_API_KEY, ALTMOUNT_MOUNT_PATH, ALTMOUNT_CATEGORY
  TIERFS_REMOTE_BASE, TIERFS_REMOTE_USER, TIERFS_REMOTE_PASS   WebDAV reader
  TIERING_NZB_DIR                       NZB archive (default: "nzb" next to TIERING_DB)
  TIERING_NEWZNAB_STATE                 indexer budgets, kept across restarts
                                        (default: "newznab_state.json" next to TIERING_DB)
  TIERING_WEEKLY_REPORT                 weekly report (default: "weekly_report.md" next to TIERING_DB)
  TIERING_MAX_BG_READS                  whole-file remote reads per rolling 20 h (default: no cap), counted in
                                        TIERING_DB; background reads wait when it is spent (see bgreads.py)
  TIERING_QUALIFY_PAR2                  default 1: prove the upload's bytes by its PAR2 and read back only a few
                                        sample chunks; 0: no PAR2 proof, so every file goes the way
                                        TIERING_QUALIFY_FULL_READ says (refused, or read back whole) (qualify.py)
  TIERING_QUALIFY_FULL_READ             default 0: a file the PAR2 cannot prove is refused (par2_unproven, nothing
                                        struck or downloaded); 1: read its whole upload back instead (qualify.py)
  ESCALATION_QUEUE_URL, ESCALATION_QUEUE_TOKEN, ESCALATION_REPO
                                        optional, all three or none: an indexer answer the client
                                        cannot read is reported to the queue as a count and the
                                        answer's structure, never its values (see escalate.py)
"""
from __future__ import annotations

import functools
import importlib
import logging
import os
import threading

log = logging.getLogger(__name__)


class WiringError(Exception):
    pass


def _mod(name: str):
    return importlib.import_module(f"{__package__}.{name}")


_clients: dict = {}
_clients_lock = threading.Lock()


def _beside_db(e, name: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(e.get("TIERING_DB", "."))), name)


class Clients:
    """The clients qualify and the weekly check share. One per process and
    environment: the Newznab client holds the indexer budgets, so two of them
    would spend the same budget twice."""

    def __init__(self, e):
        nntp, newznab, altmount = (_mod(n) for n in ("nntp_stat", "newznab", "altmount"))
        single = (e.get("TIERING_SINGLE_PROVIDER") or "").strip().lower() in ("1", "true", "yes")
        cfgs = {}
        for name in ("primary", "secondary"):
            cfg = nntp.ProviderCfg.from_env(name, e)
            if cfg is None and not (name == "secondary" and single):
                hint = " (TIERING_SINGLE_PROVIDER=1 accepts the primary alone)" if name == "secondary" else ""
                raise WiringError(f"NNTP_{name.upper()}_HOST is not set{hint}")
            cfgs[name] = cfg
        self.archive = e.get("TIERING_NZB_DIR") or _beside_db(e, "nzb")
        self.report = e.get("TIERING_WEEKLY_REPORT") or _beside_db(e, "weekly_report.md")
        state_path = e.get("TIERING_NEWZNAB_STATE") or _beside_db(e, "newznab_state.json")
        reporter = _mod("escalate").from_env("newznab", e)
        # only passed when reporting is configured: without it the client is built exactly as before
        report = {} if reporter is None else {"on_unreadable": lambda signal, raw: reporter.note("schema", signal, raw)}
        self.indexers = newznab.NewznabClient(
            newznab.load_indexers(e.get("NEWZNAB_INDEXERS", "")), state_path=state_path, **report)
        if (store := getattr(self.indexers, "_store", None)) is not None:
            store.arr_taken = lambda: _mod("arrgrabs").taken(e)  # what the arrs took counts as downloaded
        if hasattr(self.indexers, "attach_archive"):
            self.indexers.attach_archive(self.archive)  # a listing of an upload the service archived is not fetched again
        self.reader = altmount.WebDavReader()
        # a RAR set AltMount fails on ("bad volume number") is retried once in its headers' order
        self.importer = altmount.ImportClient(
            reader=self.reader, fix_nzb=_mod("nzb_order").provider_fix(cfgs["primary"]),
            fixed_dir=os.path.join(os.path.dirname(e["TIERING_DB"]), "fixed-nzb") if e.get("TIERING_DB") else None)
        # the providers count as one: an article is there when any of them has it
        self.stat_primary = nntp.Checker(*(c for c in cfgs.values() if c is not None),
                                        body_file=os.path.join(os.path.dirname(e["TIERING_DB"]), "body-yes.json") if e.get("TIERING_DB") else None)
        self.stat_secondary = None
        if cfgs["secondary"] is None:
            log.warning("TIERING_SINGLE_PROVIDER: no secondary NNTP provider; every STAT runs on the primary alone")


def read_counter(e):
    """The rolling counter of whole-file remote reads (bgreads), in the state DB; None
    without TIERING_DB. The limit is TIERING_MAX_BG_READS."""
    if not e.get("TIERING_DB"):
        return None
    bg = _mod("bgreads")
    return bg.ReadCounter(e["TIERING_DB"], bg.max_from_env(e))


def clients(env=None) -> Clients:
    e = os.environ if env is None else env
    key = tuple(sorted(e.items()))
    with _clients_lock:  # the demote worker and the weekly check may ask at the same time
        if key not in _clients:
            _clients[key] = Clients(e)
        return _clients[key]


def check(env=None) -> None:
    """Build the clients now. Raises WiringError, or the client's own error, on a missing
    setting. The runner calls it at start in APPLY; a dry run never needs the clients."""
    clients(env)


def _uses_path(e):
    def uses_path(path):
        from . import state as st
        db = st.open_db(e["TIERING_DB"])  # no TIERING_DB: KeyError, and nothing is removed
        try:
            return bool(db.execute("SELECT 1 FROM files WHERE ? IN (remote_path, twin_remote_path, twin2_remote_path) "
                                   "LIMIT 1", (path,)).fetchone())
        finally:
            db.close()
    return uses_path


def qualify_from_env(env=None):
    """Return `qualify(row) -> QualifyResult` with real clients built from env.

    The clients are built on the first call, not here: a dry run plans demotes without
    qualifying anything, so it starts before the providers, indexers and AltMount exist."""
    qualify = _mod("qualify")
    e = dict(os.environ if env is None else env)

    def run(row):
        c = clients(e)
        return qualify.qualify(row, reader=c.reader, importer=c.importer, indexers=c.indexers,
                               stop=lambda: _mod("substitute").STOP.is_set(),  # lazy: wiring loads without substitute
                               stat_primary=c.stat_primary, stat_secondary=c.stat_secondary,
                               archive_dir=c.archive, reads=read_counter(e), uses_path=_uses_path(e),
                               par2=e.get("TIERING_QUALIFY_PAR2", "1").strip().lower() not in ("0", "false", "no", "off"),
                               full_read=e.get("TIERING_QUALIFY_FULL_READ", "0").strip().lower() in ("1", "true", "yes", "on"))
    return run


def weekly_from_env(env=None):
    """Return `weekly(db) -> flagged rows`: `weekly.run_weekly` on the shared clients,
    built on the first call like qualify's."""
    weekly = _mod("weekly")
    e = dict(os.environ if env is None else env)

    def run(db, **kw):
        c = clients(e)
        return weekly.run_weekly(db, stat_primary=c.stat_primary, stat_secondary=c.stat_secondary,
                                 indexers=c.indexers, report_path=c.report, reader=c.reader,
                                 manifest_dir=e.get("TIERFS_MANIFESTS") or None, archive_dir=c.archive,
                                 importer=c.importer, uses_path=_uses_path(e),
                                 is_test=_mod("runner")._test_row, **kw)
    return run


def doubt_from_env(env=None):
    """``doubt(keys) -> int``: ``qualify.doubt_uploads`` on the shared indexer client, for the
    uploads AltMount failed to import on a night that was not an AltMount incident. Nothing
    is imported or built until the first call."""
    e = dict(os.environ if env is None else env)

    def run(keys):
        return _mod("qualify").doubt_uploads(clients(e).indexers, keys)
    return run


def room_from_env(env=None):
    """``room() -> bool``: no search site is at 15 % or less of its search or grab budget (``NewznabClient.has_room``)."""
    e = dict(os.environ if env is None else env)

    def run():
        return getattr(clients(e).indexers, "has_room", lambda: True)()
    return run


def strike_from_env(env=None):
    """``strike(keys) -> int``: ``qualify.strike_uploads`` on the shared indexer client, for uploads
    that had to be repaired from their PAR2. Nothing is built until the first call."""
    e = dict(os.environ if env is None else env)

    def run(keys):
        return _mod("qualify").strike_uploads(clients(e).indexers, keys)
    return run


def altmount_ok_from_env(env=None):
    """``ok() -> bool``: AltMount's WebDAV answers a listing of its root."""
    e = dict(os.environ if env is None else env)

    def ok() -> bool:
        try:
            clients(e).reader.listdir("/")
            return True
        except Exception:  # noqa: BLE001
            return False
    return ok


LIVE_MAX_REFUSED = 6  # a live stitch tries this many imports before it gives up (the background swap: 3)


def substitute_deps(cfg, env=None, short_lived=False, live=False):
    """The live substitute's dependencies (`substitute.Deps`) on the shared clients.
    `short_lived`: the caller's process ends soon, so the hash build is left to the runner.
    `live`: for a live stitch, which a viewer waits on: a candidate's articles are checked by a
    sample (`qualify.stat_sample`), not one by one, and more candidates are tried, of any
    resolution class (`donor`: the pick only fills a stretch, scaled into our picture)."""
    e = dict(os.environ if env is None else env)
    c = clients(e)
    qualify, sub, nz, ops, notify, probe = (
        _mod(n) for n in ("qualify", "substitute", "newznab", "ops", "notify", "probe"))
    providers = qualify.present((("secondary", c.stat_secondary), ("primary", c.stat_primary)))
    dead: dict = {}
    peek_cfg = next((getattr(x, "cfg", None) for x in (c.stat_primary, c.stat_secondary)
                     if isinstance(getattr(x, "cfg", None), qualify.ProviderCfg)), None)

    def stat_raw(raw):
        if live:
            # no memory of a provider that refused once: one promote keeps these deps, and its rebuild asks the
            # pick again for up to an hour. A login refused for a moment (the provider's link limit, with the
            # stream and the fill reading) would answer "unchecked" to every later ask, unasked
            return qualify.stat_sample(raw, providers, c.archive, {})
        return qualify.stat_nzb_bytes(raw, providers, c.archive, dead)

    def on_each(path):
        return {"total": 1, "missing": 0 if c.stat_primary.whole_on_each(path) else 1}

    return sub.Deps(
        indexers=c.indexers, importer=c.importer, reader=c.reader, stat_raw=stat_raw,
        stat_both=lambda raw: qualify.stat_nzb_bytes(raw, [("each", on_each)], c.archive, {}),
        stat_pool=lambda ids: (r := c.stat_primary.check_ids(ids, both=True)).get("why") or r["missing"],  # a fully remote file: every provider for every article
        read_nzb=ops._read_restore_nzb,
        archive=lambda raw, title: nz.archive_nzb(raw, c.archive, title),
        ids_of=nz.nzb_segment_ids, score=qualify.score_restore,
        notify=notify.notify_from_env(), arr=notify.arr_sync_from_env(),
        manifest_dir=cfg.manifests,
        tierfs_mount=cfg.tierfs_mount, path_map=cfg.path_map,
        fit=functools.partial(qualify.Fit, max_refused=LIVE_MAX_REFUSED, donor=True) if live else qualify.Fit,
        donor=live,
        probe=probe.probe_bytes, spawn=sub.no_spawn if short_lived else None,
        peek=lambda raw: _mod("rar_peek").peek(raw, peek_cfg),
        reads=read_counter(e),
        spot_check=(lambda raw, size=None: _mod("usenet_read").spot_check(raw, c.stat_primary.cfgs, size=size))
        if getattr(c.stat_primary, "cfgs", None) else None,
        swap_day_bytes=sub.day_bytes(e),
        head_min_s=max(0.0, float(e.get("TIERING_HEAD_MIN_S") or 1200.0)),
        open_holders=lambda path: _mod("ops").scan_open_holders(path, ignore_comm=()),
        plex=_mod("plex_watch").WatchState() if e.get("PLEX_URL") and e.get("PLEX_TOKEN") else None,
        heard=(lambda p: _mod("switch_live").heard(_mod("switch_live").Plex(e["PLEX_URL"], e["PLEX_TOKEN"]), p))
        if e.get("PLEX_URL") and e.get("PLEX_TOKEN") else None,
        runtime_tol_s=float(e.get("SUBSTITUTE_RUNTIME_TOL_S") or sub.RUNTIME_TOL_S),
        runtime_tol_frac=float(e.get("SUBSTITUTE_RUNTIME_TOL_FRAC") or sub.RUNTIME_TOL_FRAC))


def undo_deps(cfg, env=None):
    """The few things `substitute.undo_substitute` needs, with no indexer, AltMount or provider
    client built: the by-hand undo of a swap works with only the local paths and, where they are
    set, the arr and Plex."""
    e = dict(os.environ if env is None else env)
    sub, notify = _mod("substitute"), _mod("notify")
    return sub.Deps(
        indexers=None, importer=None, reader=None, stat_raw=None, read_nzb=None, archive=None,
        ids_of=None, score=None, notify=notify.notify_from_env(env=e), arr=notify.arr_sync_from_env(e),
        manifest_dir=cfg.manifests, tierfs_mount=cfg.tierfs_mount, path_map=cfg.path_map,
        spawn=sub.no_spawn)
