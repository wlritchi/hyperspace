"""The processes of a harness: the environment of a process that the client
starts, and the start time of a process."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path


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


def process_start(pid: int) -> str:
    """The start time of a process (field 22 of /proc/<pid>/stat), so that
    a reused pid is not the same process. "" if it cannot be read, for
    example off Linux."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat[stat.rfind(")") + 2 :].split()[19]
    except (OSError, IndexError):
        return ""


def started_at(pid: int) -> float | None:
    """The start time of a process, in seconds since the epoch: field 22 of
    /proc/<pid>/stat is in clock ticks after the boot time of /proc/stat."""
    ticks = process_start(pid)
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return int(line.split()[1]) + int(ticks) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        pass
    return None
