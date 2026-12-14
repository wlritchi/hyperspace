"""The `agy` driver of the launcher: agy sessions as TUIs in tmux.

See "The agy driver" in the agy sessions spec. agy has no background mode,
so the driver runs each agy process in a tmux session of its own tmux server
(`tmux -L hyperspace`). A conversation is live on this host while a process
holds the `flock` of its presence file (G-4). The driver reads the locks in
`/proc/locks` and never takes a lock itself.
"""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import subprocess
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import httpx

from hyperspace_client import projects
from hyperspace_client.api import ApiError
from hyperspace_client.builtin.agy import install as agy_install
from hyperspace_client.builtin.agy import turns as agy_turns
from hyperspace_client.builtin.agy.adapter import HARNESS, Agy
from hyperspace_client.harness_api import LocalSession
from hyperspace_client.launch_common import (
    EMPTY_JOB_AGE,
    FOREIGN_LAUNCH,
    IDLE_STOP,
    MAX_RESUMES,
    MAX_SESSIONS,
    RECHECK,
    RESTORE_RETRY_MAX,
    RESUME_WINDOW,
    DirectLaunch,
    child_env,
    installed_version,
    needs_process,
    process_start,
    queued_reopen,
    save_launch_links,
    source_id,
    without_option,
)
from hyperspace_client.notices import after_sync
from hyperspace_client.status import printable
from hyperspace_client.sync import Context, Syncer
from hyperspace_client.teleport import restore_held
from hyperspace_protocol import (
    CAP_LAUNCH,
    CAP_WAKE,
    MAX_HEARTBEAT_SESSIONS,
    HeartbeatRequest,
    Launch,
    LaunchRequest,
)

log = logging.getLogger("hyperspace")

SOCKET = "hyperspace"
# Another socket name, for tests.
SOCKET_ENV = "HYPERSPACE_TMUX_SOCKET"
# The settings of the driver's tmux server when the user has no
# `$XDG_CONFIG_HOME/hyperspace/tmux.conf`. Ctrl+Z goes back to the attach
# list, as from `claude attach` (A-2 in the attach spec).
TMUX_CONF = "bind -n C-z detach-client\nset -g status off\n"
# Read by the subspace agy plugin: with it, the plugin can use its tmux
# fallback to deliver a message to the agy pane.
NUDGE_ENV = "SUBSPACE_AGY_TMUX_NUDGE"
# The longest wait for a new agy process to hold the presence lock.
START_TIMEOUT = 120.0
# After agy holds the presence lock of a launch, the driver checks the pane
# for the trust prompt this long.
TRUST_SETTLE = 3.0
_POLL = 0.5
_TMUX_TIMEOUT = 10.0
# The text of agy 1.5.22's trust prompt (G-7).
TRUST_PROMPT = "Do you trust the contents of this project?"
# The prefix of the tmux session of a managed agy process, with the id of the
# conversation that it has open.
AGY_PREFIX = "agy-"
# The prefix of the tmux session of an agy process with no conversation with a
# log: a new session from `attach --new`, or a process after `/clear` (see the
# attach new harness spec and the agy clear spec).
NEW_PREFIX = "new-"
# Variables of the client's terminal or Claude Code session that the tmux
# server and agy must not get, in addition to the session variables of the harnesses.
_NOT_INHERITED = ("TMUX", "TMUX_PANE", "CLAUDE_CODE_MESSAGING_SOCKET")
# The lines of the pane that a failure logs.
_LOG_LINES = 5
# The default idle time before the TUI of a `ready` session stops. The cache
# of agy does not depend on the process, so the time only limits the cost of
# a restart (see the agy plugin spec).
IDLE_STOP_OPEN = 10 * 60.0
# The time between two checks of the installed agy plugin.
PLUGIN_CHECK = 600.0


def unavailable(
    agy: str, tmux: str = "tmux", locks: Path = Path("/proc/locks")
) -> str | None:
    """Why this host cannot run the driver, or None if it can."""
    missing = [name for name in (agy, tmux) if shutil.which(name) is None]
    if missing:
        return f"{' and '.join(missing)} not on the PATH"
    if not locks.is_file():
        return f"no {locks}"
    return None


def tmux_config(config_home: Path, state_dir: Path) -> Path:
    """The configuration of the driver's tmux server: the user's file, else
    a file with the driver's settings. Never `~/.tmux.conf`, whose plugins
    can restore or save sessions (G-10)."""
    own = config_home / "tmux.conf"
    if own.is_file():
        return own
    path = state_dir / "tmux.conf"
    try:
        if path.read_text() == TMUX_CONF:
            return path
    except OSError:
        pass
    state_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(TMUX_CONF)
    return path


@dataclass(frozen=True)
class Live:
    """A process that holds the presence lock of a conversation."""

    pid: int
    # True if the process is the pane of a session of the driver's tmux
    # server; else it runs in a terminal of the user.
    managed: bool
    # The tmux session of a managed process.
    tmux_session: str | None = None


class TmuxError(Exception):
    pass


@dataclass(frozen=True)
class Pane:
    """The first pane of a tmux session: its pid, the creation time of the
    session (epoch seconds), whether a client is attached to the session, and
    the start directory of the session."""

    pid: int
    created: float
    attached: bool
    path: str


@dataclass
class Tmux:
    """The driver's tmux server. Each command runs with the launcher's child
    environment, so that a server that the command starts keeps no variable
    of a session, and with no `TMUX`, so that it works in the user's tmux."""

    config: Path
    socket: str = SOCKET
    binary: str = "tmux"

    def _base(self) -> list[str]:
        return [self.binary, "-L", self.socket, "-f", str(self.config)]

    @staticmethod
    def _env() -> dict[str, str]:
        env = child_env()
        for name in _NOT_INHERITED:
            env.pop(name, None)
        return env

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [*self._base(), *args],
                check=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_TMUX_TIMEOUT,
                env=self._env(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TmuxError(f"tmux {args[0]}: {exc}") from None

    def sessions(self) -> dict[str, int]:
        """The pane pid of each session. A server that does not run has no
        sessions."""
        return {name: pane.pid for name, pane in self.panes().items()}

    def panes(self) -> dict[str, Pane]:
        """The pane of each session."""
        fields = ("session_name", "pane_pid", "session_created", "session_attached")
        form = "\t".join(f"#{{{f}}}" for f in (*fields, "session_path"))
        done = self._run(["list-panes", "-a", "-F", form])
        out: dict[str, Pane] = {}
        if done.returncode != 0:
            return out
        for line in done.stdout.splitlines():
            name, pid, created, attached, path = (line.split("\t", 4) + [""] * 5)[:5]
            if name and pid.isdigit() and created.isdigit():
                pane = Pane(int(pid), float(created), attached not in ("", "0"), path)
                out.setdefault(name, pane)
        return out

    def new(self, name: str, cwd: str, env: Mapping[str, str], argv: list[str]) -> None:
        """Start a session whose pane runs `argv` with no shell, so that the
        pane pid is the pid of the command (G-5). The server keeps the
        environment of the client that started it, so the variables of this
        command go with `-e`."""
        args = ["new-session", "-d", "-s", name, "-c", cwd]
        for key, value in env.items():
            args += ["-e", f"{key}={value}"]
        done = self._run([*args, "--", *argv])
        if done.returncode != 0:
            raise TmuxError(
                f"tmux new-session: {done.stderr.strip() or done.returncode}"
            )

    def rename(self, old: str, new: str) -> bool:
        return self._run(["rename-session", "-t", f"={old}", new]).returncode == 0

    def kill(self, name: str) -> None:
        self._run(["kill-session", "-t", f"={name}"])

    def clients(self) -> set[str]:
        """The sessions that a tmux client is attached to."""
        done = self._run(["list-clients", "-F", "#{session_name}"])
        if done.returncode != 0:
            # A server that does not run has no clients.
            return set()
        return {line for line in done.stdout.splitlines() if line}

    def capture(self, name: str) -> str:
        done = self._run(["capture-pane", "-p", "-t", f"={name}:"])
        return done.stdout if done.returncode == 0 else ""

    def attach_argv(self, name: str) -> list[str]:
        """The command that attaches this terminal to a session. `env -u`
        removes `TMUX`, so that tmux attaches also inside the user's tmux."""
        return ["env", "-u", "TMUX", *self._base(), "attach-session", "-t", f"={name}"]


def session_name(sid: str) -> str:
    return AGY_PREFIX + sid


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


def _last_lines(text: str) -> str:
    lines = [line.rstrip() for line in printable(text).splitlines() if line.strip()]
    return " | ".join(lines[-_LOG_LINES:]) or "no output"


@dataclass(frozen=True)
class Started:
    """The result of a start of agy: the conversation id, else the
    reason of the failure."""

    session: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class NewStart:
    """A new agy process with no first prompt, in the tmux session `name`."""

    name: str | None = None
    pid: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class Settled:
    """The result of a settle of a tmux session. `session` is the conversation
    of agy that gives the name of the session. `stopped` is True if the driver
    killed agy because it had no conversation with a log."""

    session: str | None = None
    stopped: bool = False


@dataclass
class AgyDriver:
    ctx: Context
    adapter: Agy
    tmux: Tmux
    interval: int
    # Act on launches; with False, act only on wakes.
    stay: bool = False
    resume_held: bool = False
    launches: bool | Literal["own"] = True
    agy_args: list[str] = field(default_factory=list[str])
    # No start while this many agy processes run on the host.
    max_sessions: int = MAX_SESSIONS
    # The workspace of a launch with no workspace.
    workspace: str = ""
    # True if the client configuration excludes a workspace from backups.
    excluded: Callable[[str], bool] = lambda _: False
    # The idle time before the TUI of a `ready` session, or of a session
    # that waits for a message, stops. 0: no such stops.
    idle_stop: float = IDLE_STOP_OPEN
    # Install and update the agy plugin in this state directory, or None.
    plugin_dir: Path | None = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    # Session id to the change stamp of its files at the last sync.
    _seen: dict[str, tuple[int, ...]] = field(
        default_factory=dict[str, tuple[int, ...]]
    )
    # The sessions that a process of the driver ran at the last tick.
    _managed: set[str] = field(default_factory=set[str])
    _resumes: dict[str, deque[float]] = field(default_factory=dict[str, deque[float]])
    _limited: set[str] = field(default_factory=set[str])
    _exists_logged: set[str] = field(default_factory=set[str])
    # The new tmux sessions that keep their name, logged once.
    _kept_logged: set[str] = field(default_factory=set[str])
    _capped: bool = False
    # Session id to (start of its idle time, time of the last read of the
    # status, idle time before a stop or None), as in `Launcher.stop_idle`.
    _idle_checked: dict[str, tuple[float, float, float | None]] = field(
        default_factory=dict[str, tuple[float, float, float | None]]
    )
    _plugin_checked: float | None = None
    # True if the Hyperspace plugin is installed and enabled: its hooks keep
    # the turn records.
    plugin_active: bool = False
    # With `resume_held`: the time of the next restore of the held
    # sessions, or None after a restore with no failure.
    _restore_at: float | None = float("-inf")
    _restore_wait: float = 0.0

    harness = HARNESS

    @property
    def config_dir(self) -> Path:
        return self.adapter.config_dir

    @property
    def agy(self) -> str:
        return self.adapter.agy

    def context(self) -> Context:
        """A context with the agy adapter. It reads `ctx.api` each time,
        because a new login replaces it."""
        return Context(self.ctx.api, self.ctx.state, self.adapter, self.ctx.host)

    # --- Liveness ----------------------------------------------------------------

    def _held(self) -> dict[int, set[str]]:
        """The conversations whose presence lock each pid holds."""
        return self.adapter.holders()

    @staticmethod
    def tmux_name(sid: str) -> str:
        """The name of the tmux session of a conversation."""
        return session_name(sid)

    def live(self) -> dict[str, Live]:
        """The conversations that a process on this host has open."""
        held = self._held()
        if not held:
            return {}
        try:
            panes = {pid: name for name, pid in self.tmux.sessions().items()}
        except TmuxError as exc:
            log.warning("agy: %s", exc)
            panes = {}
        out: dict[str, Live] = {}
        for pid, sids in held.items():
            name = panes.get(pid)
            for sid in sids:
                out[sid] = Live(pid, name is not None, name)
        return out

    # --- Sync --------------------------------------------------------------------

    def sync_changed(self, also: set[str] | None = None) -> int:
        """Sync each session whose log or database changed since its last
        sync, and the sessions in `also`. Return the number of syncs."""
        count = 0
        for session in self.adapter.discover():
            sid = session.session_id
            stamp = self.adapter.change_stamp(sid)
            if stamp[:2] == (-1, -1):
                continue
            if self._seen.get(sid) == stamp and sid not in (also or ()):
                continue
            try:
                synced = self.sync(session)
            except (OSError, ValueError) as exc:
                # A local error applies to this session only.
                log.warning("%s: %s: %s", sid, type(exc).__name__, exc)
                continue
            if synced:
                self._seen[sid] = stamp
                count += 1
        return count

    def sync(self, session: LocalSession) -> bool:
        """Sync one session. Return False if it must be synced again."""
        ctx = self.context()
        state = ctx.state
        sid = session.session_id
        record = state.session(HARNESS, sid)
        workspace = self.adapter.sync_workspace(sid, record.workspace)
        if self.excluded(workspace):
            log.info("%s: workspace %s is excluded", sid, workspace)
            return True
        with state.try_lock(HARNESS, sid) as locked:
            if not locked:
                return False
            try:
                result = Syncer(ctx, session, workspace).run()
            except ApiError as exc:
                log.warning("%s: %s", sid, exc)
                return False
            branches = (result.session or {}).get("branches", [])
            after_sync(ctx, self.adapter, session, [b["host"] for b in branches])
        if result.uploaded:
            log.info("%s: uploaded %d bytes", sid, result.uploaded)
        return True

    # --- Ticks ---------------------------------------------------------------------

    def acts_on_wakes(self) -> bool:
        return self.ctx.api.has_capability(CAP_WAKE)

    def heartbeat(
        self, live: list[str], wakes: bool, launches: bool, final: bool = False
    ) -> None:
        request: HeartbeatRequest = {
            "interval": self.interval,
            "source": source_id(self.config_dir),
            "sessions": [
                {"harness": HARNESS, "session_id": sid}
                for sid in live[:MAX_HEARTBEAT_SESSIONS]
            ],
            "harnesses": [HARNESS],
        }
        if wakes:
            request["wakes"] = True
        if launches:
            request["launches"] = True
        if final:
            request["final"] = True
        self.ctx.api.heartbeat(request)

    def final_heartbeat(self) -> None:
        self.heartbeat([], wakes=False, launches=False, final=True)

    def tick(self) -> list[str]:
        """Send the heartbeat, sync the changed sessions, resume the sessions
        that need a process, and act on launches. Return the live
        sessions."""
        found = self.live()
        managed = {sid for sid, run in found.items() if run.managed}
        # A process of the driver that exits can have written its last steps
        # since the last tick.
        exited = self._managed - set(found)
        self._managed = managed
        # The server skips a listed session that it does not have.
        live = list(found)
        try:
            self.settle(EMPTY_JOB_AGE)
            wakes = self.acts_on_wakes()
            acts = self.stay and self.ctx.api.has_capability(CAP_LAUNCH)
            launches = acts and self.launches is True
            # The heartbeat lists a new session from the tick after its first
            # sync.
            self.heartbeat(live, wakes, launches)
            self.sync_changed(exited)
            if self.resume_held:
                self.restore()
            if self.resume_held or wakes:
                self.resume_needed(found)
            if launches:
                self.launch_pending()
            elif acts and self.launches == "own":
                self.reject_foreign_launches()
            self.check_plugin()
            self.stop_idle(found)
        except (ApiError, httpx.HTTPError, OSError) as exc:
            log.warning("agy: %s: %s", type(exc).__name__, exc)
        return live

    # --- The plugin ----------------------------------------------------------------

    def check_plugin(self) -> None:
        """At the start and every `PLUGIN_CHECK`: install or update the
        plugin, if the driver has a `plugin_dir`, and see if it is active."""
        now = self.clock()
        if (
            self._plugin_checked is not None
            and now - self._plugin_checked < PLUGIN_CHECK
        ):
            return
        self._plugin_checked = now
        try:
            client = installed_version()
            if self.plugin_dir is not None and client is not None:
                done = agy_install.ensure(self.agy, self.plugin_dir, client)
                if done.startswith("installed "):
                    log.info("agy: plugin: %s", done)
            found = agy_install.installed(self.agy)
        except (OSError, ValueError) as exc:
            log.warning("agy: plugin: %s", exc)
            return
        self.plugin_active = found is not None and found.enabled

    # --- Idle stop ---------------------------------------------------------------

    def idle_since(self, sid: str, pid: int) -> float | None:
        """When the process `pid` of the session became idle, from the
        turn record of the hooks, or None if it is not idle. An open question
        is idle. A process with no turn record is idle since its start, but
        only if the plugin's hooks run."""
        turn = agy_turns.load(self.ctx.state, sid)
        if turn is None or not turn.of(pid, process_start(pid)):
            return started_at(pid) if self.plugin_active else None
        if turn.running:
            return turn.asked
        if not turn.fully_idle:
            return None
        return turn.ended

    def stop_after(self, sid: str) -> float | None:
        """The idle time after which the TUI of the session stops, from its
        status on the server, or None if it does not stop. As
        `Launcher.stop_after`, with the agy idle time."""
        if queued_reopen(self.ctx.state, HARNESS, sid):
            return None
        event = self.ctx.api.state(HARNESS, sid).get("status")
        if event is None:
            return None
        status = event["status"]
        if status == "done":
            return IDLE_STOP
        if self.idle_stop <= 0:
            return None
        if status == "ready":
            return self.idle_stop
        if (
            status == "waiting"
            and event.get("wake") == "message"
            and self.stay
            and self.acts_on_wakes()
        ):
            return self.idle_stop
        return None

    def stop_idle(self, found: Mapping[str, Live]) -> None:
        """Stop the managed TUIs that are idle for the time that their
        status gives. A TUI with an attached tmux client does not stop: a
        person can type a prompt that no hook sees yet. See "Idle stop and
        close" in the agy plugin spec."""
        managed = {
            sid: run
            for sid, run in found.items()
            if run.managed and run.tmux_session is not None
        }
        self._idle_checked = {
            k: v for k, v in self._idle_checked.items() if k in managed
        }
        if not managed:
            return
        try:
            attached = self.tmux.clients()
        except TmuxError as exc:
            log.warning("agy: no idle stop: %s", exc)
            return
        now = self.wall()
        for sid, run in managed.items():
            if run.tmux_session in attached:
                continue
            since = self.idle_since(sid, run.pid)
            if since is None or now - since < IDLE_STOP:
                continue
            seen = self._idle_checked.get(sid)
            if seen is not None and seen[0] == since and now - seen[1] < RECHECK:
                after = seen[2]
            else:
                after = self.stop_after(sid)
                self._idle_checked[sid] = (since, now, after)
            if after is None or now - since < after:
                continue
            self._stop(sid, run, since)

    def _stop(self, sid: str, run: Live, since: float) -> None:
        """Stop the TUI if it is still idle since `since`, with the
        session's sync lock held, so that no other process writes its
        status meanwhile."""
        name = run.tmux_session
        if name is None:
            return
        with self.ctx.state.try_lock(HARNESS, sid) as locked:
            if not locked:
                return
            after = self.stop_after(sid)
            try:
                if (
                    after is None
                    or self.idle_since(sid, run.pid) != since
                    or self.wall() - since < after
                    or name in self.tmux.clients()
                ):
                    self._idle_checked.pop(sid, None)
                    return
                self.tmux.kill(name)
            except TmuxError as exc:
                log.warning("%s: no idle stop: %s", sid, exc)
                return
        self._idle_checked.pop(sid, None)
        log.info("%s: stopped the idle agy TUI %s", sid, name)

    def restore(self) -> None:
        """With `--resume-held`: restore the held agy sessions that have no
        local conversation, at the first tick. After a failure, try again at
        later ticks with a doubling wait, as the Claude Code launcher does."""
        if self._restore_at is None or self.clock() < self._restore_at:
            return
        try:
            result = restore_held(self.context(), self.adapter, self.workspace)
        except (ApiError, httpx.HTTPError, OSError) as exc:
            log.warning("agy: restore of held sessions: %s", exc)
        else:
            log.info("agy: restored %d held sessions", result.restored)
            if not result.failed:
                self._restore_at = None
                return
        wait = max(self._restore_wait * 2, self.interval)
        self._restore_wait = min(wait, RESTORE_RETRY_MAX)
        self._restore_at = self.clock() + self._restore_wait
        log.info("agy: restore again in %d s", self._restore_wait)

    def resume_needed(self, found: Mapping[str, Live]) -> None:
        filters: dict[str, str | list[str]] = (
            {"open": "1"} if self.resume_held else {"wake": "pending"}
        )
        held = self.ctx.api.all_sessions(
            None, harness=HARNESS, lease_host=self.ctx.host, **filters
        )
        running = len({run.pid for run in found.values()})
        waiting = 0
        for summary in held:
            sid = summary["session_id"]
            prompt = needs_process(
                summary, self.ctx.host, sid in found, self.resume_held
            )
            if prompt is None:
                continue
            if running >= self.max_sessions:
                waiting += 1
            elif self.resume(sid, prompt, summary["state"]["lease"].get("workspace")):
                running += 1
        if waiting and not self._capped:
            log.warning(
                "agy: %d agy processes run (at most %d); %d resumes wait",
                running,
                self.max_sessions,
                waiting,
            )
        self._capped = bool(waiting)

    # --- Starts ----------------------------------------------------------------------

    def _env(self, launch: Mapping[str, str] | None = None) -> dict[str, str]:
        return {NUDGE_ENV: "1", **(launch or {})}

    def _wait(self, name: str, sid: str | None, trust: bool = False) -> Started:
        """Wait until the pane of the tmux session `name` holds the presence
        lock of `sid`, or of any conversation if `sid` is None. With `trust`,
        also fail when the pane shows the trust prompt."""
        deadline = self.clock() + START_TIMEOUT
        screen = ""
        found: str | None = None
        settle = 0.0
        while True:
            pid = self.tmux.sessions().get(name)
            if pid is None:
                return Started(reason=f"agy exited: {_last_lines(screen)}")
            screen = self.tmux.capture(name) or screen
            if trust and TRUST_PROMPT in screen:
                return Started(reason="trust")
            if found is None:
                held = self._held().get(pid, set())
                if sid is not None and sid in held:
                    found = sid
                elif sid is not None and held:
                    return Started(
                        reason=f"agy opened the conversation {min(held)}, not {sid}"
                    )
                elif sid is None and len(held) == 1:
                    found = next(iter(held))
                if found is not None:
                    if not trust:
                        return Started(session=found)
                    settle = self.clock() + TRUST_SETTLE
            elif self.clock() >= settle:
                return Started(session=found)
            if self.clock() >= deadline:
                return Started(
                    reason=f"no presence lock after {START_TIMEOUT:.0f} s: "
                    f"{_last_lines(screen)}"
                )
            self.sleep(_POLL)

    def resume(
        self, sid: str, prompt: str | None, home: str | None = None, wait: bool = True
    ) -> bool:
        """Resume the conversation in tmux, with `prompt` as its first turn
        (G-3). Start agy in `home` (the lease workspace) if it is here, else
        in the recorded workspace. With no `wait` (a resume for attach), do
        not wait for agy: the user sees the pane at once. Return True if agy
        started."""
        now = self.clock()
        recent = self._resumes.setdefault(sid, deque[float]())
        while recent and now - recent[0] >= RESUME_WINDOW:
            recent.popleft()
        if len(recent) >= MAX_RESUMES:
            if sid not in self._limited:
                self._limited.add(sid)
                log.error(
                    "%s: resumed %d times in an hour; no resume", sid, len(recent)
                )
            return False
        self._limited.discard(sid)
        # A second process would also write the conversation (G-9).
        if sid in self.live():
            log.info("%s: not resumed: a process has it open", sid)
            return False
        name = session_name(sid)
        panes = self.tmux.panes()
        if name in panes:
            # After `/clear`, the pane holds a different conversation (H-4).
            self._settle(name, panes[name], EMPTY_JOB_AGE, set(panes))
        if name in self.tmux.sessions():
            if sid not in self._exists_logged:
                self._exists_logged.add(sid)
                log.warning(
                    "%s: not resumed: the tmux session %s exists, but no process"
                    " holds the presence lock of the conversation",
                    sid,
                    name,
                )
            return False
        self._exists_logged.discard(sid)
        if not self.adapter.has_conversation(sid):
            log.warning("%s: not resumed: no local conversation", sid)
            return False
        recorded = self.ctx.state.session(HARNESS, sid).workspace
        workspace = next(
            (
                w
                for w in (home, recorded, self.adapter.workspace(sid))
                if w
                and os.path.isabs(w)
                and os.path.isdir(w)
                and not self.adapter.no_workspace(w)
            ),
            None,
        )
        if workspace is None:
            log.warning("%s: not resumed: no workspace", sid)
            return False
        if prompt is not None and not self.adapter.trusts(workspace):
            log.warning("%s: not resumed: agy does not trust %s", sid, workspace)
            return False
        argv = [self.agy, *self.agy_args, "--conversation", sid]
        if prompt is not None:
            argv += ["-i", prompt]
        recent.append(self.clock())
        self._record_workspace(sid, workspace)
        try:
            self.tmux.new(name, workspace, self._env(), argv)
        except TmuxError as exc:
            log.warning("%s: resume failed: %s", sid, exc)
            return False
        if not wait:
            log.info("%s: started in %s", sid, workspace)
            return True
        started = self._wait(name, sid)
        if started.session is None:
            self.tmux.kill(name)
            log.warning("%s: resume failed: %s", sid, started.reason)
            return False
        log.info("%s: resumed in %s", sid, workspace)
        return True

    def _record_workspace(self, sid: str, workspace: str) -> None:
        """The workspace of a conversation whose metadata gives none (see
        `Agy.sync_workspace`)."""
        state = self.ctx.state
        record = state.session(HARNESS, sid)
        if record.workspace != workspace:
            record.workspace = workspace
            state.save_session(record, ("workspace",))

    def launch_argv(self, item: Launch | LaunchRequest) -> list[str]:
        """The request's model and effort over the host's options. agy has
        no option for the launch name."""
        argv = [self.agy, *self.agy_args]
        for key in ("model", "effort"):
            value = item.get(key)
            if value is not None:
                argv = [*without_option(argv, "--" + key), f"--{key}={value}"]
        return [*argv, "-i", item.get("prompt", "")]

    def start(
        self,
        item: Launch | LaunchRequest,
        workspace: str,
        tag: str,
        launch_env: Mapping[str, str] | None = None,
    ) -> Started:
        """Start a new conversation in the tmux session `launch-<tag>`, and
        rename the session to `agy-<id>` when agy holds the presence lock of
        the new conversation (G-5)."""
        if not self.adapter.trusts(workspace):
            # The check is before the start: with `-i`, agy runs the first
            # turn behind its trust prompt (G-7). Trust is the user's choice.
            return Started(reason=trust_reason(workspace))
        name = f"launch-{tag}"
        try:
            self.tmux.new(
                name, workspace, self._env(launch_env), self.launch_argv(item)
            )
        except TmuxError as exc:
            return Started(reason=str(exc))
        started = self._wait(name, None, trust=True)
        if started.session is None:
            self.tmux.kill(name)
            if started.reason == "trust":
                return Started(reason=trust_reason(workspace))
            return started
        sid = started.session
        if not self.tmux.rename(name, session_name(sid)):
            log.warning("%s: tmux session %s keeps its name", sid, name)
        self._record_workspace(sid, workspace)
        log.info("%s: started in %s", sid, workspace)
        return started

    def _running(self) -> int:
        """The number of agy processes: those that hold a presence lock, and
        those in a pane of the tmux server. A new agy holds no presence lock
        before its first message."""
        pids = {run.pid for run in self.live().values()}
        try:
            pids |= set(self.tmux.sessions().values())
        except TmuxError as exc:
            log.warning("agy: %s", exc)
        return len(pids)

    def launch_pending(self, launch_id: str | None = None) -> bool:
        """Claim pending launches of agy once, or only `launch_id`. Return
        True if the process limit held a launch."""
        if not self.launches or not self.ctx.api.has_capability(CAP_LAUNCH):
            return False
        api = self.ctx.api
        candidates = (
            [launch_id]
            if launch_id is not None
            else [item["launch"] for item in api.pending_launches(HARNESS)]
        )
        running = self._running()
        for lid in candidates:
            if running >= self.max_sessions:
                if not self._capped:
                    log.warning("agy: process limit holds pending launches")
                self._capped = True
                return True
            try:
                item = api.claim_launch(HARNESS, lid)
            except ApiError as exc:
                if exc.status == 409:
                    continue
                raise
            workspace = item.get("workspace") or self.workspace
            if not Path(workspace).is_absolute() or not Path(workspace).is_dir():
                api.fail_launch(
                    HARNESS, lid, "workspace must be an absolute existing directory"
                )
                continue
            if not item.get("prompt"):
                api.fail_launch(HARNESS, lid, "launch prompt is empty")
                continue
            marker = {"HYPERSPACE_LAUNCH": lid}
            for link in ("parent", "origin"):
                value = item.get(link)
                if value:
                    marker["HYPERSPACE_LAUNCH_" + link.upper()] = value
            started = self.start(item, workspace, lid, marker)
            if started.session is None:
                api.fail_launch(HARNESS, lid, started.reason or "agy did not start")
                continue
            running += 1
            sid = started.session
            save_launch_links(
                self.ctx.state,
                HARNESS,
                sid,
                lid,
                item.get("parent"),
                item.get("origin"),
            )
            self._sync_new(sid)
            try:
                api.link_launch(HARNESS, lid, sid)
            except ApiError as exc:
                if exc.status != 409:
                    raise
                log.error("launch %s: conflicting session link: %s", lid, exc)
        return False

    def _send_project(self, sid: str) -> None:
        """Send the saved project of a session. The hook of the first message
        can upload the conversation before the settle, and the sync sends the
        project only with an upload."""
        try:
            projects.send_project(self.ctx.api, self.ctx.state, HARNESS, sid)
        except (ApiError, httpx.HTTPError) as exc:
            log.warning("%s: project: %s", sid, exc)

    def _sync_new(self, sid: str) -> None:
        """Sync a new conversation, if agy wrote its first step."""
        path = self.adapter.log_path(sid)
        session = self.adapter.session_for_transcript(path)
        if session is not None and path.is_file():
            self.sync(session)

    def launch_direct(self, item: LaunchRequest) -> DirectLaunch:
        """Start a session on this host with no launch record (see the
        direct launch spec)."""
        if not self.launches:
            return DirectLaunch(reason="launches are off on this host")
        workspace = item.get("workspace") or self.workspace
        if not Path(workspace).is_absolute() or not Path(workspace).is_dir():
            return DirectLaunch(
                reason="workspace must be an absolute existing directory"
            )
        if not item.get("prompt"):
            return DirectLaunch(reason="launch prompt is empty")
        if self._running() >= self.max_sessions:
            return DirectLaunch(
                reason=f"the host is at its limit of {self.max_sessions} agy processes"
            )
        started = self.start(item, workspace, f"direct-{os.getpid()}")
        if started.session is None:
            return DirectLaunch(reason=started.reason)
        save_launch_links(
            self.ctx.state,
            HARNESS,
            started.session,
            None,
            item.get("parent"),
            item.get("origin"),
        )
        self._sync_new(started.session)
        return DirectLaunch(session=started.session, job=session_name(started.session))

    def reject_foreign_launches(self) -> None:
        """Fail pending launches of agy that another host made."""
        api = self.ctx.api
        for item in api.pending_launches(HARNESS):
            if item["caller"] == self.ctx.host:
                continue
            lid = item["launch"]
            try:
                api.claim_launch(HARNESS, lid)
                api.fail_launch(HARNESS, lid, FOREIGN_LAUNCH)
            except ApiError as exc:
                if exc.status != 409:
                    log.warning("agy: launch %s: %s", lid, exc)
                continue
            log.info("agy: rejected foreign launch %s", lid)

    # --- New sessions from attach, and settles ----------------------------------

    def start_new(self, workspace: str) -> NewStart:
        """Start agy in `workspace` with no first prompt, for `attach --new`.
        There is no trust check: agy makes no conversation and runs nothing
        before the first message, and the user can answer the trust prompt
        (H-1 and H-2 in the attach new harness spec)."""
        if not self.launches:
            return NewStart(reason="launches are off on this host")
        if not Path(workspace).is_absolute() or not Path(workspace).is_dir():
            return NewStart(reason="workspace must be an absolute existing directory")
        if self._running() >= self.max_sessions:
            return NewStart(
                reason=f"the host is at its limit of {self.max_sessions} agy processes"
            )
        name = NEW_PREFIX + secrets.token_hex(4)
        try:
            self.tmux.new(name, workspace, self._env(), [self.agy, *self.agy_args])
            pid = self.tmux.sessions().get(name)
        except TmuxError as exc:
            return NewStart(reason=str(exc))
        if pid is None:
            return NewStart(reason="agy exited at its start")
        log.info("agy: started %s in %s", name, workspace)
        return NewStart(name, pid)

    def finish(self, pid: int) -> Settled:
        """Settle the tmux session of the agy process `pid` when its attach
        ends. If agy exited, sync the logs that changed."""
        try:
            panes = self.tmux.panes()
        except TmuxError as exc:
            log.warning("agy: %s", exc)
            return Settled()
        found = next(((n, p) for n, p in panes.items() if p.pid == pid), None)
        if found is None:
            self.sync_changed()
            return Settled()
        return self._settle(*found, min_age=0.0, names=set(panes))

    def settle(self, min_age: float) -> None:
        """Settle each tmux session of a managed agy process. Stop agy with
        no conversation with a log only in a session at least `min_age`
        seconds old: `attach --new` can end before it settles its session, for
        example when an SSH connection breaks."""
        try:
            panes = self.tmux.panes()
        except TmuxError as exc:
            log.warning("agy: %s", exc)
            return
        for name, pane in panes.items():
            if name.startswith((AGY_PREFIX, NEW_PREFIX)):
                self._settle(name, pane, min_age, set(panes))
        projects.drop_gone_process_projects(self.ctx.state, HARNESS, process_start)

    def _settle(
        self, name: str, pane: Pane, min_age: float, names: set[str]
    ) -> Settled:
        """Give the tmux session the name of the conversation of its pane (see
        "The settle of the tmux sessions" in the agy clear spec). If the pane
        holds only conversations with no log (for example after `/clear`,
        H-4), an `agy-` session gets a `new-` name. Kill a `new-` session with
        no conversation with a log, if it has no attached client and is at
        least `min_age` seconds old."""
        held = self._held().get(pane.pid, set())
        own = name.removeprefix(AGY_PREFIX) if name.startswith(AGY_PREFIX) else None
        if own is not None and own in held:
            # The conversation of a launch or a resume can have no log yet.
            return Settled(session=own)
        logged = sorted(s for s in held if self.adapter.log_path(s).is_file())
        if logged:
            sid = logged[0]
            target = session_name(sid)
            if target not in names and self.tmux.rename(name, target):
                log.info("%s: tmux session %s is now %s", sid, name, target)
            elif name not in self._kept_logged:
                self._kept_logged.add(name)
                log.warning("%s: tmux session %s keeps its name", sid, name)
            if os.path.isabs(pane.path) and os.path.isdir(pane.path):
                self._record_workspace(sid, pane.path)
            # Without the plugin's hooks, the settle gives the conversation
            # the project that the user selected in `attach --new`.
            state = self.ctx.state
            started = process_start(pane.pid)
            claimed = projects.claim_process_project(
                state, HARNESS, pane.pid, started, sid
            )
            self._sync_new(sid)
            if claimed:
                self._send_project(sid)
            return Settled(session=sid)
        if own is not None:
            if not held:
                # The pane holds no presence lock: agy starts or exits, or
                # the pane is not agy. Keep the name.
                return Settled()
            # After `/clear`, the conversation of the pane has no message.
            # The name `agy-<own>` must be free for a resume of `own`.
            new = NEW_PREFIX + secrets.token_hex(4)
            if not self.tmux.rename(name, new):
                return Settled()
            log.info("%s: tmux session %s is now %s after /clear", own, name, new)
            name = new
        if pane.attached or self.wall() - pane.created < min_age:
            return Settled()
        self.tmux.kill(name)
        projects.drop_process_project(self.ctx.state, HARNESS, pane.pid)
        log.info("agy: stopped %s: agy has no conversation with a message", name)
        return Settled(stopped=True)


def trust_reason(workspace: str) -> str:
    return f"agy does not trust {workspace}; run agy there once and choose Yes"
