"""The processes of a harness: the environment of a process that the client
starts, and the start time and the ancestors of a process. On Linux the data
comes from /proc, and on macOS from `ps`."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

# The format of `ps -o lstart=` in the C locale.
_LSTART = "%a %b %d %H:%M:%S %Y"
# A hook runs `ps`: a hung command must not stop it.
_PS_SECONDS = 5.0


def session_vars() -> tuple[str, ...]:
    """The variables that a harness process must not get from this client:
    the session variables of all registered harnesses, and the launch
    marker."""
    # A local import: the registry imports `harness_api`, which imports
    # this module.
    from hyperspace_client import registry

    return (
        *registry.session_vars(),
        "HYPERSPACE_LAUNCH",
        "HYPERSPACE_LAUNCH_PARENT",
        "HYPERSPACE_LAUNCH_ORIGIN",
    )


def child_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for a harness process that this client starts."""
    dropped = session_vars()
    env = {k: v for k, v in os.environ.items() if k not in dropped}
    env.update(extra or {})
    return env


def _ps(args: list[str]) -> str | None:
    """The output of `ps` with `args`, in the C locale and with times in UTC,
    or None if `ps` fails."""
    try:
        result = subprocess.run(
            ["ps", *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            timeout=_PS_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _stat_fields(pid: int) -> list[str] | None:
    """The fields of /proc/<pid>/stat after the process name, which can
    contain spaces. The first is field 3."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return stat[stat.rfind(")") + 2 :].split()


def process_start(pid: int) -> str:
    """The start time of a process, so that a reused pid is not the same
    process. On Linux it is field 22 of /proc/<pid>/stat. On macOS it is the
    output of `ps -o lstart=` in UTC, for example "Tue Dec  1 10:00:00 2026".
    "" if it cannot be read."""
    if sys.platform == "darwin":
        out = _ps(["-o", "lstart=", "-p", str(pid)])
        return out.strip() if out is not None else ""
    fields = _stat_fields(pid)
    return fields[19] if fields is not None and len(fields) > 19 else ""


def started_at(pid: int) -> float | None:
    """The start time of a process, in seconds since the epoch, or None if
    it cannot be read. On Linux, field 22 of /proc/<pid>/stat is in clock
    ticks after the boot time of /proc/stat."""
    start = process_start(pid)
    if sys.platform == "darwin":
        try:
            moment = datetime.strptime(start, _LSTART)
        except ValueError:
            return None
        return moment.replace(tzinfo=UTC).timestamp()
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return int(line.split()[1]) + int(start) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        pass
    return None


def ancestors(pid: int, limit: int = 32) -> list[int]:
    """The parent of `pid`, its parent, and so on, nearest first, up to
    `limit` pids. Pid 1 and the pids after it are not in the list. The list
    stops at a pid whose parent cannot be read. On macOS, one `ps` gives all
    the parents."""
    if sys.platform == "darwin":
        table: dict[int, int] = {}
        for line in (_ps(["-A", "-o", "pid=", "-o", "ppid="]) or "").splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[0].isdigit() and fields[1].isdigit():
                table[int(fields[0])] = int(fields[1])
        parent_of = table.get
    else:
        parent_of = _proc_parent
    out: list[int] = []
    parent = parent_of(pid)
    while parent is not None and parent > 1 and parent not in out and len(out) < limit:
        out.append(parent)
        parent = parent_of(parent)
    return out


def _proc_parent(pid: int) -> int | None:
    fields = _stat_fields(pid)
    try:
        return int(fields[1]) if fields is not None else None
    except (ValueError, IndexError):
        return None
