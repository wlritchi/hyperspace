"""The liveness of a session from the `flock` of a file: a session is live
on this host while a process holds the lock of its file. The kit reads the
locks in `/proc/locks` and never takes a lock itself."""

from __future__ import annotations

import os
import re
from pathlib import Path

LOCKS = Path("/proc/locks")

# A line of /proc/locks for a held lock:
# "34: FLOCK  ADVISORY  WRITE 280489 00:26:35226332 0 EOF". A blocked request
# has "->" after the number, and is not a held lock.
_LOCK_LINE = re.compile(
    r"^\d+:\s+FLOCK\s+\S+\s+\S+\s+(\d+)\s+[0-9a-f]+:[0-9a-f]+:(\d+)\s"
)


def parse_locks(text: str) -> dict[int, set[int]]:
    """The pids that hold a `flock`, by inode. A lock does not give the
    device of the stat of its file: on btrfs, `/proc/locks` gives the device
    of the file system and `stat` the device of the subvolume. Thus only the
    inode identifies a file."""
    out: dict[int, set[int]] = {}
    for line in text.splitlines():
        found = _LOCK_LINE.match(line)
        if found is not None:
            out.setdefault(int(found.group(2)), set()).add(int(found.group(1)))
    return out


def holders(
    directory: Path, suffix: str = ".lock", locks: Path = LOCKS
) -> dict[int, set[str]]:
    """The names of the files in `directory` whose lock each pid holds,
    without `suffix`. Raise OSError if `locks` cannot be read. A directory
    that cannot be read has no locks."""
    by_inode = parse_locks(locks.read_text())
    held: dict[int, set[str]] = {}
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return held
    for entry in entries:
        if not entry.name.endswith(suffix):
            continue
        try:
            inode = entry.inode()
        except OSError:
            continue
        for pid in by_inode.get(inode, ()):
            held.setdefault(pid, set()).add(entry.name.removesuffix(suffix))
    return held
