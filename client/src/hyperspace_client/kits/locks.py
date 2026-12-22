"""The liveness of a session from the `flock` of a file: a session is live
on this host while a process holds the lock of its file. The kit never takes
a lock itself.

On Linux, the kit reads the locks in `/proc/locks`. macOS has no `/proc`, and
it does not tell which process holds an `flock`: `fcntl(F_GETLK)` finds the
lock, but gives -1 as its owner. There, a process holds the lock of a file if
the file has a lock and `lsof` shows that the process has the file open.
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import struct
import subprocess
import sys
from collections.abc import Callable, Collection
from pathlib import Path

LOCKS = Path("/proc/locks")

# A line of /proc/locks for a held lock:
# "34: FLOCK  ADVISORY  WRITE 280489 00:26:35226332 0 EOF". A blocked request
# has "->" after the number, and is not a held lock.
_LOCK_LINE = re.compile(
    r"^\d+:\s+FLOCK\s+\S+\s+\S+\s+(\d+)\s+[0-9a-f]+:[0-9a-f]+:(\d+)\s"
)

# The fields of `struct flock`, in the order of each platform.
_FLOCK_LAYOUTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "darwin": ("@qqihh", ("l_start", "l_len", "l_pid", "l_type", "l_whence")),
    "linux": ("@hhqqi", ("l_type", "l_whence", "l_start", "l_len", "l_pid")),
}
# The launcher runs `lsof` at each tick: a hung command must not stop it.
_LSOF_SECONDS = 10.0
# macOS has `lsof` here. The PATH of a service can omit /usr/sbin.
_LSOF_FALLBACK = "/usr/sbin/lsof"

# Gives the output of a command. Raises OSError if the command fails.
Runner = Callable[[list[str]], str]
# Gives the pid that holds a lock on a file, -1 for a lock whose owner the
# system does not give, or None for no lock. Raises OSError if the check
# fails.
LockProbe = Callable[[Path], "int | None"]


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


def _lsof() -> str | None:
    found = shutil.which("lsof")
    if found is None and os.access(_LSOF_FALLBACK, os.X_OK):
        found = _LSOF_FALLBACK
    return found


def unavailable(locks: Path = LOCKS) -> str | None:
    """Why `holders` cannot work on this host, or None if it can."""
    if locks.is_file():
        return None
    if sys.platform == "darwin":
        return None if _lsof() is not None else "lsof not on the PATH"
    return f"no {locks}"


def holders(
    directory: Path,
    suffix: str = ".lock",
    locks: Path = LOCKS,
    pids: Collection[int] | None = None,
) -> dict[int, set[str]]:
    """The names of the files in `directory` whose lock each pid holds,
    without `suffix`. With `pids`, only these processes count. Raise OSError
    if the locks cannot be read, also if `directory` exists and cannot be
    read. A directory that does not exist has no locks."""
    if not locks.is_file():
        if sys.platform == "darwin":
            return darwin_holders(directory, suffix, pids)
        # For example a /dev/null bind mount: it reads as no locks.
        raise OSError(f"no {locks}")
    by_inode = parse_locks(locks.read_text())
    held: dict[int, set[str]] = {}
    for inode, name in _lock_files(directory, suffix):
        for pid in by_inode.get(inode, ()):
            if pids is None or pid in pids:
                held.setdefault(pid, set()).add(name)
    return held


def _lock_files(directory: Path, suffix: str) -> list[tuple[int, str]]:
    """The inode and the name without `suffix` of each file in `directory`
    with the suffix. Raise OSError if the directory exists and cannot be
    read: a lock file that the scan does not see can have a holder."""
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return []
    out: list[tuple[int, str]] = []
    for entry in entries:
        if not entry.name.endswith(suffix):
            continue
        try:
            inode = entry.inode()
        except FileNotFoundError:
            # A process that released its lock removed the file.
            continue
        out.append((inode, entry.name.removesuffix(suffix)))
    return out


def lock_owner(path: Path, platform: str = sys.platform) -> int | None:
    """The owner of a lock on `path` that stops a write lock: a pid, or -1 if
    the system does not give it. None if the file has no lock or does not
    exist: a process that releases its lock can remove the file. Raise
    OSError if the check fails, because then the file can have a lock.

    `fcntl(F_GETLK)` only asks: it takes no lock, so it cannot stop a harness
    from taking one. On macOS it also finds an `flock`, with -1 as the owner.
    On Linux it finds only POSIX locks."""
    layout = _FLOCK_LAYOUTS.get(platform)
    if layout is None:
        raise OSError(f"no lock check on {platform}")
    layout_format, names = layout
    request = {
        "l_type": fcntl.F_WRLCK,
        "l_whence": os.SEEK_SET,
        "l_start": 0,
        "l_len": 0,  # to the end of the file
        "l_pid": 0,
    }
    packed = struct.pack(layout_format, *(request[name] for name in names))
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        reply = fcntl.fcntl(fd, fcntl.F_GETLK, packed)
    finally:
        # This process holds no lock on the file, so the close releases none.
        os.close(fd)
    result = dict(zip(names, struct.unpack(layout_format, reply), strict=True))
    if result["l_type"] == fcntl.F_UNLCK:
        return None
    return result["l_pid"]


def run_lsof(args: list[str]) -> str:
    """The output of `lsof` with `args`. Exit status 1 is not a failure:
    `lsof` gives it when a file or a pid that it was asked about has no
    match."""
    lsof = _lsof()
    if lsof is None:
        raise OSError("lsof not on the PATH")
    try:
        result = subprocess.run(
            [lsof, *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_LSOF_SECONDS,
            check=False,
        )
    except subprocess.SubprocessError as exc:
        raise OSError(f"lsof: {exc}") from exc
    if result.returncode not in (0, 1):
        raise OSError(f"lsof: exit status {result.returncode}")
    return result.stdout


def parse_lsof(text: str) -> dict[int, set[int]]:
    """The pids that have a file open, by inode, from the output of
    `lsof -F pi`: a `p<pid>` line starts the files of a process, and an
    `i<inode>` line gives the inode of one file."""
    out: dict[int, set[int]] = {}
    pid: int | None = None
    for line in text.splitlines():
        field, value = line[:1], line[1:]
        if field == "p":
            pid = int(value) if value.isdigit() else None
        elif field == "i" and pid is not None and value.isdigit():
            out.setdefault(int(value), set()).add(pid)
    return out


def darwin_holders(
    directory: Path,
    suffix: str = ".lock",
    pids: Collection[int] | None = None,
    run: Runner = run_lsof,
    probe: LockProbe = lock_owner,
) -> dict[int, set[str]]:
    """`holders` with no `/proc/locks` (macOS). A lock with a known owner
    belongs to that pid. For a lock with no known owner (an `flock`), each
    process that has the file open holds it. With `pids`, `lsof` reads only
    the files of these processes, which is faster. Raise OSError if the
    check of a lock or `lsof` fails."""
    held: dict[int, set[str]] = {}
    unknown: dict[int, set[str]] = {}
    paths: list[str] = []
    for inode, name in _lock_files(directory, suffix):
        owner = probe(directory / (name + suffix))
        if owner is None:
            continue
        if owner > 0:
            if pids is None or owner in pids:
                held.setdefault(owner, set()).add(name)
            continue
        unknown.setdefault(inode, set()).add(name)
        paths.append(str(directory / (name + suffix)))
    if not unknown or (pids is not None and not pids):
        return held
    args = ["-n", "-P", "-w", "-F", "pi"]
    if pids is not None:
        args += ["-p", ",".join(str(pid) for pid in sorted(pids))]
    else:
        args += ["--", *paths]
    for inode, owners in parse_lsof(run(args)).items():
        for pid in owners:
            if pids is None or pid in pids:
                held.setdefault(pid, set()).update(unknown.get(inode, ()))
    return {pid: names for pid, names in held.items() if names}
