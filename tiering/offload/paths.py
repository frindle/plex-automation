"""Share path <-> disk path mapping (see "Path namespaces" in tiering/OFFLOAD_DESIGN.md).

The database holds the share path, the one Plex and the arrs report. File
operations need the path on the disk's own mount. TIERING_PATH_MAP holds one
`share_prefix=disk_prefix` entry per disk, comma separated; several entries may
share one share prefix (one per disk).
"""

from __future__ import annotations

import os
import re


def _norm_prefix(p: str) -> str:
    p = os.path.normpath(p.strip())
    return p if p == "/" else p.rstrip("/")


def _mounted(path: str) -> bool:
    """A real mount: an unmounted array disk is an empty folder on the root file system, which
    has the device of its parent."""
    return os.stat(path).st_dev != os.stat(os.path.dirname(path)).st_dev


def expand_disks(pattern: str, need_tail: bool = True) -> list[str]:
    """`/mnt/disk*/tail` -> every mounted array disk `/mnt/disk<N>` (N digits only, so not
    /mnt/disks; numeric order) with `tail` appended. need_tail: the disk must hold that folder
    (the library). Nothing found is an error, never an empty list: files would look gone."""
    head, star, tail = pattern.partition("/disk*")
    if not star or "*" in tail or "*" in head or (tail and not tail.startswith("/")):
        raise ValueError(f"bad disk pattern {pattern!r}; only /mnt/disk* style is understood")
    out = []
    try:
        names = os.listdir(head or "/")
    except OSError:
        names = []
    for n in sorted((n for n in names if re.fullmatch(r"disk[0-9]+", n)), key=lambda n: int(n[4:])):
        d = f"{head}/{n}"
        if os.path.islink(d) or not os.path.isdir(d) or not _mounted(d):
            continue
        if not need_tail or os.path.isdir(d + tail):
            out.append(d + tail)
    if not out:
        raise ValueError(f"{pattern!r} matches no mounted array disk"
                         + (" that has the folder" if need_tail else ""))
    return out


def stub_roots(spec) -> list[str]:
    """TIERFS_STUB_ROOTS as a list; an entry with /disk* expands to every mounted array disk."""
    out: list[str] = []
    for r in (spec or "").split(","):
        r = r.strip()
        if r:
            out.extend(expand_disks(r, need_tail=False) if "*" in r else [r])
    return out


def parse_path_map(spec) -> list[tuple[str, str]]:
    """Parse `share=disk,share=disk` into (share_prefix, disk_prefix) pairs, longest
    share prefix first (the order of equal-length entries is kept). One `*` form: a side
    with /disk* (`/data=/mnt/disk*/data/Media`, or `/mnt/disk*/data/Media=/data/Media` for the
    gate) becomes one entry per mounted array disk that has the folder."""
    pairs: list[tuple[str, str]] = []
    for item in (spec or "").split(","):
        item = item.strip()
        if not item:
            continue
        share, sep, disk = item.partition("=")
        if not sep or not share.strip() or not disk.strip():
            raise ValueError(f"bad path map entry {item!r}; expected share_prefix=disk_prefix")
        if "*" in item:
            starred = share if "*" in share else disk
            for d in expand_disks(_norm_prefix(starred)):
                pairs.append((_norm_prefix(d), _norm_prefix(disk)) if starred is share
                             else (_norm_prefix(share), _norm_prefix(d)))
            continue
        pairs.append((_norm_prefix(share), _norm_prefix(disk)))
    pairs.sort(key=lambda p: len(p[0]), reverse=True)  # sort is stable
    return pairs


def _under(path: str, prefix: str) -> bool:
    return prefix == "/" or path == prefix or path.startswith(prefix + "/")


def disk_paths(path, pairs, exists=os.path.lexists) -> list[str]:
    """Every existing disk path for a share path. A path already under a disk
    prefix is kept as is. Only the longest matching share prefix that yields an
    existing candidate counts. The caller refuses unless exactly one comes back."""
    path = os.path.normpath(str(path))
    for _share, disk in pairs:
        if _under(path, disk):
            return [path] if exists(path) else []
    out: list[str] = []
    seen_len = None
    for share, disk in pairs:  # longest share prefix first
        if not _under(path, share):
            continue
        if out and len(share) != seen_len:
            break
        cand = os.path.normpath(disk + path[len(share):] if share != "/" else disk + path)
        if exists(cand):
            if cand not in out:
                out.append(cand)
            seen_len = len(share)
    return out


def open_noatime(path, flags=os.O_RDONLY) -> int:
    """os.open that does not move the file's access time (O_NOATIME), so our own whole-file
    reads (hash, scrub, verify) are never mistaken for a play by the idle clock
    (`Runner._local_reads`). The kernel allows O_NOATIME only to the file's owner (or with
    CAP_FOWNER) and answers EPERM otherwise; then the file is opened plainly. A system
    without O_NOATIME opens plainly too. Close the descriptor yourself."""
    flag = getattr(os, "O_NOATIME", 0)
    if flag:
        try:
            return os.open(path, flags | flag)
        except PermissionError:
            pass
    return os.open(path, flags)


def fopen_noatime(path, mode="rb", buffering=-1):
    """open(path, "rb") for a file object, through open_noatime."""
    if mode not in ("rb", "r"):
        raise ValueError("read only")
    fd = open_noatime(path)
    try:
        return os.fdopen(fd, mode, buffering)
    except BaseException:
        os.close(fd)
        raise
