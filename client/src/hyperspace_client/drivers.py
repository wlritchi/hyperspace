"""A launcher with more than one harness driver.

See "Harness drivers in the launcher" in the agy sessions spec. Each driver
has its harness config directory, and the launcher holds the host lock of
each directory and sends one heartbeat for each. The launcher checks the
availability of each driver at its start and every `AVAILABILITY_CHECK`
seconds, and starts a driver when it becomes available.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import httpx

from hyperspace_client.api import ApiError
from hyperspace_client.launch_common import (
    MAX_SESSIONS,
    RESTART,
    drop_inherited_locks,
    host_lock,
    installed_version,
    takeover_waits,
)

log = logging.getLogger("hyperspace")

AVAILABILITY_CHECK = 600.0


class Driver(Protocol):
    @property
    def harness(self) -> str: ...

    def tick(self) -> list[str]:
        """One tick of the driver. Return the live sessions."""
        ...

    def final_heartbeat(self) -> None: ...


@dataclass
class Slot:
    """A driver that the launcher can run, and its state."""

    harness: str
    config_dir: Path
    # Why the host cannot run the driver now, or None.
    unavailable: Callable[[], str | None]
    make: Callable[[], Driver]
    driver: Driver | None = None
    lock: int | None = None
    # The reason that the launcher logged last, so that it logs it once.
    logged: str | None = None


@dataclass
class Group:
    slots: list[Slot]
    state_dir: Path
    host: str
    interval: int
    # Stop after this many seconds with no live session; None: never.
    idle_exit: float | None
    stays: bool = False
    max_sessions: int = MAX_SESSIONS
    before_tick: Callable[[], None] | None = None
    installed: Callable[[], str | None] = installed_version
    version: str | None = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    _stack: ExitStack = field(default_factory=ExitStack)
    _checked: float | None = None
    _upgrade: str | None = None

    @property
    def locks(self) -> list[int]:
        return [s.lock for s in self.slots if s.lock is not None]

    def _note(self, slot: Slot, reason: str | None) -> None:
        if reason is not None and reason != slot.logged:
            log.warning("launcher: %s: %s", slot.harness, reason)
        slot.logged = reason

    def check(self) -> None:
        """Start each driver that is available and whose lock this launcher
        gets."""
        self._checked = self.clock()
        for slot in self.slots:
            if slot.driver is not None:
                continue
            reason = slot.unavailable()
            if reason is not None:
                self._note(slot, f"not available ({reason}); no heartbeat")
                continue
            lock = self._stack.enter_context(
                host_lock(
                    self.state_dir,
                    self.host,
                    slot.config_dir,
                    stays=self.stays,
                    max_sessions=self.max_sessions,
                )
            )
            if lock is None:
                self._note(slot, "a launcher already runs for it")
                continue
            slot.lock = lock
            slot.driver = slot.make()
            if slot.logged is not None:
                log.info("launcher: %s: available", slot.harness)
            slot.logged = None
        drop_inherited_locks()

    def close(self) -> None:
        self._stack.close()

    def running(self) -> list[Driver]:
        return [s.driver for s in self.slots if s.driver is not None]

    def run(self, max_ticks: int | None = None) -> int:
        """Run the drivers. Return 0 when the launcher stops, `RESTART` for a
        new client version, or 1 if no driver started."""
        self.check()
        if not self.running():
            return 1
        last_live = self.clock()
        ticks = 0
        while max_ticks is None or ticks < max_ticks:
            ticks += 1
            if (
                self._checked is None
                or self.clock() - self._checked >= AVAILABILITY_CHECK
            ):
                self.check()
            if not self.stays and any(
                takeover_waits(self.state_dir, self.host, s.config_dir)
                for s in self.slots
                if s.driver is not None
            ):
                log.info("launcher: a launcher with --stay takes over; stopping")
                return 0
            if self.before_tick is not None:
                self.before_tick()
            live = False
            for driver in self.running():
                if driver.tick():
                    live = True
            if live:
                last_live = self.clock()
            elif (
                self.idle_exit is not None
                and self.clock() - last_live >= self.idle_exit
            ):
                for driver in self.running():
                    try:
                        driver.final_heartbeat()
                    except (ApiError, httpx.HTTPError) as exc:
                        log.warning("launcher: last heartbeat: %s", exc)
                log.info("launcher: no live session; stopping")
                return 0
            if self.upgraded():
                return RESTART
            self.sleep(self.interval)
        return 0

    def upgraded(self) -> bool:
        """As `Launcher.upgraded`: a new installed version that two ticks
        found."""
        found = self.installed()
        if self.version is None or found is None or found == self.version:
            self._upgrade = None
            return False
        if found != self._upgrade:
            self._upgrade = found
            log.info("launcher: client %s is installed", found)
            return False
        log.info("launcher: restart from client %s to %s", self.version, found)
        return True
