"""The harness plugins of this installation. See "The registry" in the
harness plugins spec.

Each entry point of the group `hyperspace.harnesses` gives a `Harness`. The
registry loads an entry point only when a command needs its harness. It
loads only installed distributions, never code from the workspace or from
the server.
"""

from __future__ import annotations

import importlib.metadata
import logging
import os
from collections.abc import Mapping
from importlib.metadata import EntryPoint

from hyperspace_client.harness_api import API_VERSION, Current, Harness

log = logging.getLogger("hyperspace")

GROUP = "hyperspace.harnesses"
# The harness of a command that names none, for example the default of
# `hyperspace hook --harness`.
DEFAULT = "claude-code"
# The harnesses that come first in each list, and in the selection of the
# current session (see "The current session" in the harness plugins
# spec). The other harnesses follow in name order.
FIRST = ("claude-code", "agy")

# The harnesses of the tests (see `use`), else None.
_override: dict[str, Harness] | None = None
# The entry points by name, with the names that more than one distribution
# registers. Read once for each process.
_points: dict[str, EntryPoint] | None = None
# The loaded harnesses, and None for an entry point that failed to load.
_loaded: dict[str, Harness | None] = {}


class UnknownHarness(Exception):
    def __init__(self, name: str) -> None:
        super().__init__(f"no harness plugin for {name!r} is installed")
        self.name = name


def use(harnesses: Mapping[str, Harness] | None) -> None:
    """Use `harnesses` in place of the entry points, or the entry points
    again if None. For tests."""
    global _override, _points
    _override = dict(harnesses) if harnesses is not None else None
    _points = None
    _loaded.clear()


def _order(name: str) -> tuple[int, str]:
    return (FIRST.index(name), "") if name in FIRST else (len(FIRST), name)


def _entry_points() -> dict[str, EntryPoint]:
    global _points
    if _points is not None:
        return _points
    by_name: dict[str, list[EntryPoint]] = {}
    for point in importlib.metadata.entry_points(group=GROUP):
        by_name.setdefault(point.name, []).append(point)
    _points = {}
    for name, points in by_name.items():
        dists = {p.dist.name if p.dist is not None else p.value for p in points}
        if len(dists) > 1:
            # A built-in name does not win: the user must remove one.
            log.warning(
                "harness %s: registered by more than one distribution (%s); not used",
                name,
                ", ".join(sorted(dists)),
            )
            continue
        _points[name] = points[0]
    return _points


def names() -> list[str]:
    """The names of the registered harnesses, in the order of `FIRST`, then
    by name. This loads no plugin."""
    found = _override.keys() if _override is not None else _entry_points().keys()
    return sorted(found, key=_order)


def find(name: str) -> Harness | None:
    """The harness `name`, or None if no usable plugin registers it."""
    if _override is not None:
        return _override.get(name)
    if name in _loaded:
        return _loaded[name]
    point = _entry_points().get(name)
    harness = _load(point) if point is not None else None
    _loaded[name] = harness
    return harness


def _load(point: EntryPoint) -> Harness | None:
    try:
        value: object = point.load()
    except Exception as exc:  # noqa: BLE001
        # The client continues without this harness.
        log.warning("harness %s: %s: %s", point.name, type(exc).__name__, exc)
        return None
    if not isinstance(value, Harness):
        log.warning("harness %s: %s is not a Harness", point.name, point.value)
        return None
    if value.api_version != API_VERSION:
        log.warning(
            "harness %s: interface version %s; this client has version %d",
            point.name,
            value.api_version,
            API_VERSION,
        )
        return None
    if value.name != point.name:
        log.warning("harness %s: the plugin gives the name %s", point.name, value.name)
        return None
    return value


def get(name: str) -> Harness:
    """The harness `name`. Raise UnknownHarness if no usable plugin
    registers it."""
    harness = find(name)
    if harness is None:
        raise UnknownHarness(name)
    return harness


def harnesses() -> list[Harness]:
    """Each usable harness, in the order of `names`. This loads all
    plugins."""
    out: list[Harness] = []
    for name in names():
        harness = find(name)
        if harness is not None:
            out.append(harness)
    return out


def session_vars() -> tuple[str, ...]:
    """The session variables of all harnesses."""
    return tuple(v for h in harnesses() for v in h.session_vars)


def current(
    env: Mapping[str, str] | None = None,
) -> tuple[Harness, Current] | None:
    """The harness and the session that run this command, from the
    environment. If more than one harness finds a session: the only one
    whose result is direct, else the first in the order of `names`. None if
    no harness finds a session."""
    env = os.environ if env is None else env
    found: list[tuple[Harness, Current]] = []
    for harness in harnesses():
        if harness.current_session is None:
            continue
        result = harness.current_session(env)
        if result is not None:
            found.append((harness, result))
    direct = [f for f in found if f[1].direct]
    if len(direct) == 1:
        return direct[0]
    return found[0] if found else None
