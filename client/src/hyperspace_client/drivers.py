"""The core tick of the launcher, and a launcher with one or more harness
drivers.

See "Drivers" in the harness plugins spec. A driver gives primitives, and
`Ticker` does each tick of it: the heartbeat, the work of the driver, the
idle stop, the restore of held sessions, the resumes, and the launches. A
`Group` runs the tickers of a launcher. It holds the host lock of the
config directory of each driver, checks the availability of each driver at
its start and every `AVAILABILITY_CHECK` seconds, and starts a driver when
it becomes available (see "Harness drivers in the launcher" in the
agy sessions spec).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import httpx

from hyperspace_client import hook_core, registry, status
from hyperspace_client import trust as trust_mod
from hyperspace_client.api import ApiError, NotFound
from hyperspace_client.harness_api import (
    Driver,
    HookEvent,
    Integration,
    Live,
    LocalSession,
    Trust,
)
from hyperspace_client.launch_common import (
    FOREIGN_LAUNCH,
    IDLE_STOP,
    MAX_SESSIONS,
    RECHECK,
    RESTART,
    RESTORE_RETRY_MAX,
    Detach,
    DirectLaunch,
    Installation,
    changes,
    detach,
    drop_inherited_locks,
    host_lock,
    installation,
    needs_process,
    queued_reopen,
    save_launch_links,
    send_heartbeat,
    takeover_waits,
)
from hyperspace_client.state import State
from hyperspace_client.teleport import restore_held
from hyperspace_protocol import CAP_LAUNCH, CAP_WAKE, Launch, LaunchRequest

log = logging.getLogger("hyperspace")

AVAILABILITY_CHECK = 600.0
# Seconds between two checks of the plugin of Hyperspace in a harness.
PLUGIN_CHECK = 600.0
WORKSPACE_REASON = "workspace must be an absolute existing directory"


def _workspace_ok(workspace: str) -> bool:
    return Path(workspace).is_absolute() and Path(workspace).is_dir()


@dataclass
class _Kit:
    """The `TickKit` of one tick (see "The tick kit" in the observed
    sessions spec). It queues the status writes at once, and keeps the
    sessions that the tick syncs after `maintain`."""

    state: State
    harness: str
    sessions: dict[str, LocalSession] = field(default_factory=dict[str, LocalSession])

    def _take(self, session: LocalSession) -> bool:
        if session.harness != self.harness:
            log.warning(
                "launcher: %s: the driver gave a session of harness %s",
                self.harness,
                session.harness,
            )
            return False
        self.sessions[session.session_id] = session
        return True

    def status(self, event: HookEvent) -> None:
        if not self._take(event.session):
            return
        try:
            hook_core.queue_status(self.state, event)
        except Exception as exc:  # noqa: BLE001
            # As for a hook: the status must not stop the backup.
            log.warning(
                "launcher: %s: %s: status: %s: %s",
                self.harness,
                event.session.session_id,
                type(exc).__name__,
                exc,
            )

    def end(self, session: LocalSession, note: str) -> None:
        if not self._take(session):
            return
        if status.end(self.state, session.harness, session.session_id, note):
            log.info("%s: done; %s", session.session_id, note)

    def sync(self, session: LocalSession) -> None:
        self._take(session)


@dataclass
class Ticker:
    """The core tick of one driver (see "Drivers" in the harness plugins
    spec), and the state of the core for it."""

    driver: Driver
    # The plugin of Hyperspace in the harness, if the plugin has one.
    integration: Integration | None = None
    # The client version for the install of the plugin, or None: no
    # install.
    client: Callable[[], str | None] = lambda: None
    # The trust part of the harness, if the plugin has one. A launch starts
    # only in a workspace that it trusts.
    trust: Trust | None = None
    # Session id to (start of its idle time, time of the last read of its
    # status, idle time before a stop or None).
    _idle_checked: dict[str, tuple[float, float, float | None]] = field(
        default_factory=dict[str, tuple[float, float, float | None]]
    )
    # True while the cap on processes holds resumes or launches, so that
    # the launcher logs it once.
    _capped: bool = False
    _launch_capped: bool = False
    # The earliest time of the next restore of held sessions; None after a
    # restore with no failure.
    _restore_at: float | None = float("-inf")
    _restore_wait: float = 0.0
    _plugin_checked: float | None = None
    # Starts a detached `hyperspace` command, for the syncs of the kit.
    start: Detach = detach

    @property
    def harness(self) -> str:
        return self.driver.harness

    @property
    def noun(self) -> str:
        found = registry.find(self.harness)
        return found.process_noun if found is not None else self.harness

    def untrusted(self, workspace: str) -> str | None:
        """The reason if the harness does not trust `workspace`, else None.
        Writes the trust of a linked worktree of a trusted main checkout if
        the harness needs it (see "Worktrees" in the workspace trust
        spec)."""
        if self.trust is None or self.trust.ensure(workspace):
            return None
        found = registry.find(self.harness)
        name = found.display_name if found is not None else self.harness
        return trust_mod.launcher_reason(name, workspace, self.driver.ctx.host)

    def _warn(self, text: str, *args: object) -> None:
        log.warning("launcher: %s: " + text, self.harness, *args)

    def _info(self, text: str, *args: object) -> None:
        log.info("launcher: %s: " + text, self.harness, *args)

    def acts_on_wakes(self) -> bool:
        """True if this launcher resumes a session for a wake request."""
        return self.driver.ctx.api.has_capability(CAP_WAKE)

    def tick(self, before: Callable[[], None] | None = None) -> list[str]:
        """One tick: the heartbeat, the work of the driver, the check of the
        plugin, the idle stop, the restore of held sessions with
        `--resume-held`, the resumes, and with `--stay` the launches. Return
        the live sessions. Call `before` first, for example to keep the
        token cache alive."""
        d = self.driver
        found = d.live()
        live = list(found)
        try:
            if before is not None:
                before()
            # Send the heartbeat before the resumes, so that a stale `live`
            # from before a restart clears. The heartbeat lists a new session
            # from the tick after its first sync.
            wakes = self.acts_on_wakes()
            acts = d.stay and d.ctx.api.has_capability(CAP_LAUNCH)
            launches = acts and d.launches is True
            send_heartbeat(
                d.ctx,
                d.harness,
                d.config_dir,
                live,
                d.interval,
                unclosed=d.unclosed(),
                wakes=wakes,
                launches=launches,
            )
            self.maintain(found)
            self.check_plugin()
            self.stop_idle(found)
            if d.resume_held:
                self.restore()
            if d.resume_held or wakes:
                self.resume_needed(found)
            if launches:
                self.launch_pending()
            elif acts and d.launches == "own":
                self.reject_foreign_launches()
        except (ApiError, httpx.HTTPError, OSError) as exc:
            # The next tick tries again.
            self._warn("%s: %s", type(exc).__name__, exc)
        return live

    def maintain(self, found: Mapping[str, Live]) -> None:
        """Call `maintain` of the driver with a kit. Then start a checkpoint
        for each session that the driver gave to the kit, also if `maintain`
        raised an error. A status write that the kit queued goes to the
        server after the appends of that checkpoint."""
        d = self.driver
        kit = _Kit(d.ctx.state, d.harness)
        try:
            d.maintain(found, kit)
        finally:
            for session in kit.sessions.values():
                argv = ["--quiet", "sync", "--checkpoint"]
                argv += ["--transcript", str(session.transcript)]
                try:
                    self.start(argv)
                except OSError as exc:
                    self._warn("%s: no checkpoint: %s", session.session_id, exc)

    def live(self) -> list[str]:
        """The live sessions of the driver."""
        return list(self.driver.live())

    def final_heartbeat(self) -> None:
        d = self.driver
        send_heartbeat(
            d.ctx,
            d.harness,
            d.config_dir,
            [],
            d.interval,
            unclosed=d.unclosed(),
            final=True,
        )

    # --- The plugin ----------------------------------------------------------------

    def check_plugin(self) -> None:
        """At the first tick and every `PLUGIN_CHECK`: install or update the
        plugin of Hyperspace in the harness, and see if it is active."""
        if self.integration is None:
            return
        now = self.driver.clock()
        if (
            self._plugin_checked is not None
            and now - self._plugin_checked < PLUGIN_CHECK
        ):
            return
        self._plugin_checked = now
        try:
            self.driver.plugin_active = self.integration.check(self.client())
        except (OSError, ValueError) as exc:
            self._warn("plugin: %s", exc)

    # --- Idle stop -----------------------------------------------------------------

    def stop_after(self, sid: str) -> float | None:
        """The idle time after which the process of the session stops, from
        its status on the server, or None if it does not stop. A session that
        waits for a message stops only with `--stay`: only a wake starts it
        again, and a launcher without `--stay` can exit first. A status write
        that waits in the queue is newer than the server's status, so the
        process stays while it is not `done`."""
        d = self.driver
        if queued_reopen(d.ctx.state, d.harness, sid):
            return None
        try:
            event = d.ctx.api.state(d.harness, sid).get("status")
        except NotFound:
            return None
        if event is None:
            return None
        status = event["status"]
        if status == "done":
            return IDLE_STOP
        if d.idle_stop <= 0:
            return None
        if status == "ready":
            return d.idle_stop
        if (
            status == "waiting"
            and event.get("wake") == "message"
            and d.stay
            and self.acts_on_wakes()
        ):
            return d.idle_stop
        return None

    def stop_idle(self, found: Mapping[str, Live]) -> None:
        """Stop the process of each session that is idle for the time that
        its status gives (`stop_after`). The session stays: a resume starts
        it again. A message to the session takes the wake path, and for a
        `done` session the server refuses it, so that the sender gets a
        bounce."""
        d = self.driver
        self._idle_checked = {k: v for k, v in self._idle_checked.items() if k in found}
        for sid, run in found.items():
            since = d.idle_since(sid, run)
            if since is None:
                continue
            idle_for = d.wall() - since
            if idle_for < IDLE_STOP:
                continue
            # One check of the server for each idle period, and again after
            # RECHECK, because the status can change on another host.
            # Between the checks, the last status gives the time of the
            # stop.
            now = d.clock()
            seen = self._idle_checked.get(sid)
            if (
                seen is not None
                and seen[0] == since
                and now - seen[1] < RECHECK
                and (seen[2] is None or idle_for < seen[2])
            ):
                continue
            # The lock keeps other processes from a write of the status
            # meanwhile.
            with d.ctx.state.try_lock(d.harness, sid) as locked:
                if not locked:
                    continue
                after = self.stop_after(sid)
                self._idle_checked[sid] = (since, now, after)
                if after is None or idle_for < after:
                    continue
                # A new turn can start while the server answers.
                if d.idle_since(sid, run) != since:
                    continue
                d.stop(sid, run)

    # --- Held sessions -------------------------------------------------------------

    def restore(self) -> None:
        """With `--resume-held`: restore the held sessions at the first
        tick. After a failure, try again at later ticks with a doubling wait,
        until a restore has no failure."""
        d = self.driver
        if self._restore_at is None or d.clock() < self._restore_at:
            return
        restorer = d.restorer
        if restorer is None:
            self._restore_at = None
            return
        try:
            result = restore_held(d.context(), restorer, d.workspace)
        except (ApiError, httpx.HTTPError, OSError) as exc:
            self._warn("restore of held sessions: %s", exc)
        else:
            self._info("restored %d held sessions", result.restored)
            if not result.failed:
                self._restore_at = None
                return
        wait = max(self._restore_wait * 2, d.interval)
        self._restore_wait = min(wait, RESTORE_RETRY_MAX)
        self._restore_at = d.clock() + self._restore_wait
        self._info("restore again in %d s", self._restore_wait)

    def resume_needed(self, found: Mapping[str, Live]) -> None:
        """Resume the sessions whose lease this host holds and that need a
        process, for status with `--resume-held` or for a pending wake."""
        d = self.driver
        filters: dict[str, str | list[str]] = (
            {"open": "1"} if d.resume_held else {"wake": "pending"}
        )
        held = d.ctx.api.all_sessions(
            None, harness=d.harness, lease_host=d.ctx.host, **filters
        )
        running = d.processes()
        waiting = 0
        for summary in held:
            sid = summary["session_id"]
            prompt = needs_process(summary, d.ctx.host, sid in found, d.resume_held)
            if prompt is None:
                continue
            if running >= d.max_sessions:
                waiting += 1
            elif d.resume(sid, prompt, summary["state"]["lease"].get("workspace")):
                running += 1
        if waiting and not self._capped:
            # The cap keeps many wakes at a time from the use of all the
            # memory of a runner.
            self._warn(
                "%d %s processes run (at most %d); %d resumes wait until one stops",
                running,
                self.noun,
                d.max_sessions,
                waiting,
            )
        self._capped = bool(waiting)

    # --- Launches ------------------------------------------------------------------

    def reject_foreign_launches(self) -> None:
        """Fail pending launches that another host made."""
        d = self.driver
        for item in d.ctx.api.pending_launches(d.harness):
            if item["caller"] == d.ctx.host:
                continue
            lid = item["launch"]
            try:
                d.ctx.api.claim_launch(d.harness, lid)
                d.ctx.api.fail_launch(d.harness, lid, FOREIGN_LAUNCH)
            except ApiError as exc:
                if exc.status != 409:
                    self._warn("launch %s: %s", lid, exc)
                continue
            except httpx.HTTPError as exc:
                self._warn("launch %s: %s", lid, exc)
                continue
            self._info("rejected foreign launch %s", lid)

    def launch_pending(self, launch_id: str | None = None) -> bool:
        """Claim pending launches once, or only the caller's local request.
        Return True if the process limit held a launch."""
        d = self.driver
        api = d.ctx.api
        if not d.launches or not api.has_capability(CAP_LAUNCH):
            return False
        running = d.processes()
        candidates = (
            [launch_id]
            if launch_id is not None
            else [item["launch"] for item in api.pending_launches(d.harness)]
        )
        if not candidates or running < d.max_sessions:
            self._launch_capped = False
        for lid in candidates:
            if running >= d.max_sessions:
                if not self._launch_capped:
                    self._warn("process limit holds pending launches")
                self._launch_capped = True
                break
            self._launch_capped = False
            try:
                item = api.claim_launch(d.harness, lid)
            except ApiError as exc:
                if exc.status == 409:
                    continue
                raise
            workspace = item.get("workspace") or d.workspace
            if not _workspace_ok(workspace):
                api.fail_launch(d.harness, lid, WORKSPACE_REASON)
                continue
            if not item.get("prompt"):
                api.fail_launch(d.harness, lid, "launch prompt is empty")
                continue
            untrusted = self.untrusted(workspace)
            if untrusted is not None:
                api.fail_launch(d.harness, lid, untrusted)
                continue
            started = d.launch(item, workspace, lid)
            if started.ran:
                running += 1
            if started.session is not None:
                self.link(started.session, lid, item)
            elif started.reason is not None:
                api.fail_launch(d.harness, lid, started.reason)
            else:
                log.error("launch %s: no session reported; do not retry", lid)
        return self._launch_capped

    def link(self, sid: str, lid: str | None, item: Launch | LaunchRequest) -> None:
        """Save the links of a new session, and link the launch to it."""
        d = self.driver
        save_launch_links(
            d.ctx.state, d.harness, sid, lid, item.get("parent"), item.get("origin")
        )
        d.started(sid)
        if lid is None:
            return
        try:
            d.ctx.api.link_launch(d.harness, lid, sid)
        except ApiError as exc:
            if exc.status != 409:
                raise
            log.error("launch %s: conflicting session link: %s", lid, exc)

    def refusal(self, workspace: str, prompt: str | None) -> str | None:
        """Why the driver cannot start a session in `workspace` with the
        first message `prompt` now, or None. With None, the session gets no
        first message."""
        d = self.driver
        if not d.launches:
            return "launches are off on this host"
        if not _workspace_ok(workspace):
            return WORKSPACE_REASON
        if prompt is not None and not prompt:
            return "launch prompt is empty"
        if d.processes() >= d.max_sessions:
            return f"the host is at its limit of {d.max_sessions} {self.noun} processes"
        return None

    def launch_direct(self, item: LaunchRequest) -> DirectLaunch:
        """Start a session on this host with no launch record. See "The
        start" in the direct launch spec. It has no environment marker, so
        the core saves the links here."""
        d = self.driver
        workspace = item.get("workspace") or d.workspace
        reason = self.refusal(workspace, item.get("prompt", ""))
        if reason is None:
            reason = self.untrusted(workspace)
        if reason is not None:
            return DirectLaunch(reason=reason)
        started = d.launch(item, workspace, None)
        if started.session is not None:
            self.link(started.session, None, item)
            return DirectLaunch(session=started.session, job=started.handle)
        return DirectLaunch(
            job=started.handle,
            reason=started.reason
            or "no session reported; the session can run, do not retry",
        )


class Runner(Protocol):
    """What a `Group` runs: a `Ticker`."""

    def tick(self) -> list[str]: ...

    def live(self) -> list[str]: ...

    def final_heartbeat(self) -> None: ...


@dataclass
class Slot:
    """A driver that the launcher can run, and its state."""

    harness: str
    config_dir: Path
    # Why the host cannot run the driver now, or None. With no function,
    # the launcher does not check.
    unavailable: Callable[[], str | None] | None
    make: Callable[[], Runner]
    driver: Runner | None = None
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
    # Called before each tick, for example to keep the token cache alive.
    before_tick: Callable[[], None] | None = None
    # Returns True if a launcher with --stay waits for a host lock of this
    # launcher. This launcher then stops, so that the waiting launcher gets
    # the lock. None: check the host lock of each driver.
    takeover: Callable[[], bool] | None = None
    installed: Callable[[], Installation | None] = installation
    # The installation at the start of this process. None: no restart for
    # a change of the installation.
    at_start: Installation | None = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    _stack: ExitStack = field(default_factory=ExitStack)
    _checked: float | None = None
    _upgrade: Installation | None = None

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
            reason = slot.unavailable() if slot.unavailable is not None else None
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

    def running(self) -> list[Runner]:
        return [s.driver for s in self.slots if s.driver is not None]

    def _takeover(self) -> bool:
        if self.stays:
            return False
        if self.takeover is not None:
            return self.takeover()
        return any(
            takeover_waits(self.state_dir, self.host, s.config_dir)
            for s in self.slots
            if s.driver is not None
        )

    def run(self, max_ticks: int | None = None) -> int:
        """Run the drivers. Return 0 when the launcher stops, `RESTART` for a
        changed installation, or 1 if no driver started."""
        if self._checked is None:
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
            if self._takeover():
                # Send no last heartbeat. The sessions still run, and the new
                # launcher sends the next heartbeat for the same source.
                log.info("launcher: a launcher with --stay takes over; stopping")
                return 0
            live = False
            try:
                if self.before_tick is not None:
                    self.before_tick()
            except (ApiError, httpx.HTTPError, OSError) as exc:
                # Skip the ticks; the next round tries again. The live
                # sessions still count for the idle exit.
                log.warning("launcher: %s: %s", type(exc).__name__, exc)
                live = any(ticker.live() for ticker in self.running())
            else:
                for ticker in self.running():
                    if ticker.tick():
                        live = True
            if live:
                last_live = self.clock()
            elif (
                self.idle_exit is not None
                and self.clock() - last_live >= self.idle_exit
            ):
                for ticker in self.running():
                    try:
                        ticker.final_heartbeat()
                    except (ApiError, httpx.HTTPError) as exc:
                        log.warning("launcher: last heartbeat: %s", exc)
                log.info("launcher: no live session; stopping")
                return 0
            if self.upgraded():
                return RESTART
            self.sleep(self.interval)
        return 0

    def upgraded(self) -> bool:
        """True if the installation is not the installation that this
        process runs, and the tick before found the same installation. Thus
        an install that is not complete does not cause a restart."""
        found = self.installed()
        if self.at_start is None or found is None or found == self.at_start:
            self._upgrade = None
            return False
        if found != self._upgrade:
            self._upgrade = found
            log.info("launcher: installed: %s", changes(self.at_start, found))
            return False
        log.info("launcher: restart for: %s", changes(self.at_start, found))
        return True


def alone(
    ticker: Ticker,
    idle_exit: float | None,
    takeover: Callable[[], bool] | None = None,
    before_tick: Callable[[], None] | None = None,
    installed: Callable[[], Installation | None] = installation,
    at_start: Installation | None = None,
) -> Group:
    """A group with only `ticker`, which runs already and holds no lock of
    the group."""
    d = ticker.driver
    group = Group(
        [Slot(d.harness, d.config_dir, None, lambda: ticker, driver=ticker)],
        Path(),
        d.ctx.host,
        d.interval,
        idle_exit,
        stays=d.stay,
        before_tick=before_tick,
        takeover=takeover or (lambda: False),
        installed=installed,
        at_start=at_start,
        sleep=d.sleep,
        clock=d.clock,
    )
    group._checked = d.clock()  # pyright: ignore[reportPrivateUsage]
    return group
