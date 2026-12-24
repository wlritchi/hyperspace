"""The `agy` driver of the launcher: agy sessions as TUIs in tmux.

See "The agy driver" in the agy sessions spec. agy has no background mode,
so the driver runs each agy process in a tmux session of its own tmux server
(`tmux -L hyperspace`). A conversation is live on this host while a process
holds the `flock` of its presence file (G-4). The driver reads the locks with
the kit of `holders` and never takes a lock itself.
"""

from __future__ import annotations

import logging
import os
import secrets
import shlex
import shutil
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
from hyperspace_client.drivers import Ticker
from hyperspace_client.harness_api import (
    AttachCommand,
    Live,
    LivenessUnknown,
    LocalSession,
    NewStart,
    Pane,
    Restorer,
    Settled,
    Started,
    TickKit,
    Tmux,
    TmuxError,
    locks_unavailable,
    process_start,
    started_at,
)
from hyperspace_client.launch_common import (
    EMPTY_JOB_AGE,
    MAX_RESUMES,
    MAX_SESSIONS,
    RESUME_WINDOW,
    DirectLaunch,
    installed_version,
    without_option,
)
from hyperspace_client.notices import after_sync
from hyperspace_client.state import State
from hyperspace_client.status import printable
from hyperspace_client.sync import Context, Syncer
from hyperspace_protocol import (
    Launch,
    LaunchRequest,
    UnclosedSession,
)

log = logging.getLogger("hyperspace")

# Variables of a Claude Code session that the tmux server and agy must not
# get, if the client runs in one.
NOT_INHERITED = ("CLAUDE_CODE_MESSAGING_SOCKET",)
# Read by the subspace agy plugin: with it, the plugin can use its tmux
# fallback to deliver a message to the agy pane.
NUDGE_ENV = "SUBSPACE_AGY_TMUX_NUDGE"
# The longest wait for a new agy process to hold the presence lock.
START_TIMEOUT = 120.0
# After agy holds the presence lock of a launch, the driver checks the pane
# for the trust prompt this long.
TRUST_SETTLE = 3.0
_POLL = 0.5
# The text of agy 1.5.22's trust prompt (G-7).
TRUST_PROMPT = "Do you trust the contents of this project?"
# The prefix of the tmux session of a managed agy process, with the id of the
# conversation that it has open.
AGY_PREFIX = "agy-"
# The prefix of the tmux session of an agy process with no conversation with a
# log: a new session from `attach --new`, or a process after `/clear` (see the
# attach new harness spec and the agy clear spec).
NEW_PREFIX = "new-"
# The lines of the pane that a failure logs.
_LOG_LINES = 5
# The default idle time before the TUI of a `ready` session stops. The cache
# of agy does not depend on the process, so the time only limits the cost of
# a restart (see the agy plugin spec).
IDLE_STOP_OPEN = 10 * 60.0


def unavailable(
    agy: str, tmux: str = "tmux", locks: Path = Path("/proc/locks")
) -> str | None:
    """Why this host cannot run the driver, or None if it can."""
    missing = [name for name in (agy, tmux) if shutil.which(name) is None]
    if missing:
        return f"{' and '.join(missing)} not on the PATH"
    return locks_unavailable(locks)


def session_name(sid: str) -> str:
    return AGY_PREFIX + sid


def _last_lines(text: str) -> str:
    lines = [line.rstrip() for line in printable(text).splitlines() if line.strip()]
    return " | ".join(lines[-_LOG_LINES:]) or "no output"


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
    # Install and update the agy plugin in this state directory, or None
    # (see `check_plugin`).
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
    # True if the Hyperspace plugin is installed and enabled: its hooks keep
    # the turn records.
    plugin_active: bool = False
    _core: Ticker | None = None

    harness = HARNESS

    @property
    def config_dir(self) -> Path:
        return self.adapter.config_dir

    @property
    def agy(self) -> str:
        return self.adapter.agy

    @property
    def core(self) -> Ticker:
        """The core tick of this driver."""
        if self._core is None:
            self._core = Ticker(self, _PluginCheck(self), installed_version)
        return self._core

    @property
    def restorer(self) -> Restorer:
        return self.adapter

    def context(self) -> Context:
        """A context with the agy adapter. It reads `ctx.api` each time,
        because a new login replaces it."""
        return Context(self.ctx.api, self.ctx.state, self.adapter, self.ctx.host)

    # --- Liveness ----------------------------------------------------------------

    def _held(self) -> dict[int, set[str]]:
        """The conversations whose presence lock each pid holds. If the
        locks cannot be read, none: see "Fail closed" in the agy sessions
        spec."""
        try:
            return self.adapter.holders()
        except LivenessUnknown as exc:
            log.warning("agy: %s", exc)
            return {}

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

    # --- The primitives of the core tick ---------------------------------------

    def unclosed(self) -> list[UnclosedSession]:
        return []

    def maintain(self, live: Mapping[str, Live], kit: TickKit, /) -> None:
        """Settle the tmux sessions, and sync the changed sessions. A process
        of the driver that exits can have written its last steps since the
        last tick."""
        managed = {sid for sid, run in live.items() if run.managed}
        exited = self._managed - set(live)
        self._managed = managed
        self.settle_all(EMPTY_JOB_AGE)
        self.sync_changed(exited)

    def _turn_idle(self, sid: str, pid: int) -> float | None:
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

    def idle_since(self, session_id: str, live: Live) -> float | None:
        """When the managed TUI of the session became idle. A TUI with an
        attached tmux client does not stop: a person can type a prompt that
        no hook sees yet. See "Idle stop and close" in the agy plugin
        spec."""
        if not live.managed or live.handle is None or live.pid is None:
            return None
        try:
            if live.handle in self.tmux.clients():
                return None
        except TmuxError as exc:
            log.warning("agy: no idle stop: %s", exc)
            return None
        return self._turn_idle(session_id, live.pid)

    def stop(self, session_id: str, live: Live) -> None:
        if live.handle is None:
            return
        try:
            self.tmux.kill(live.handle)
        except TmuxError as exc:
            log.warning("%s: no idle stop: %s", session_id, exc)
            return
        log.info("%s: stopped the idle agy TUI %s", session_id, live.handle)

    # --- Entry points for the tests: thin wrappers into the core tick -------------

    def tick(self) -> list[str]:
        """One core tick (see `drivers.Ticker.tick`)."""
        return self.core.tick()

    def final_heartbeat(self) -> None:
        self.core.final_heartbeat()

    def check_plugin(self) -> None:
        self.core.check_plugin()

    def stop_idle(self, found: Mapping[str, Live]) -> None:
        self.core.stop_idle(found)

    def restore(self) -> None:
        self.core.restore()

    def resume_needed(self, found: Mapping[str, Live]) -> None:
        self.core.resume_needed(found)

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
        if prompt is not None and not self.adapter.ensure_trust(workspace):
            log.warning("%s: not resumed: %s", sid, trust_reason(workspace))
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
        if not self.adapter.ensure_trust(workspace):
            # The check is before the start: with `-i`, agy runs the first
            # turn behind its trust prompt (G-7). Only `hyperspace trust` or
            # `--trust` trusts a new workspace (see the workspace trust spec).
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

    def processes(self) -> int:
        """The number of agy processes: those that hold a presence lock, and
        those in a pane of the tmux server. A new agy holds no presence lock
        before its first message."""
        pids = {run.pid for run in self.live().values()}
        try:
            pids |= set(self.tmux.sessions().values())
        except TmuxError as exc:
            log.warning("agy: %s", exc)
        return len(pids)

    def launch(
        self, item: Launch | LaunchRequest, workspace: str, launch_id: str | None
    ) -> Started:
        marker: dict[str, str] = {}
        if launch_id is not None:
            marker["HYPERSPACE_LAUNCH"] = launch_id
            for link in ("parent", "origin"):
                value = item.get(link)
                if value:
                    marker["HYPERSPACE_LAUNCH_" + link.upper()] = value
        tag = launch_id or f"direct-{os.getpid()}"
        started = self.start(item, workspace, tag, marker or None)
        if started.session is None:
            return Started(reason=started.reason or "agy did not start")
        return Started(started.session, handle=session_name(started.session))

    def started(self, session_id: str) -> None:
        self._sync_new(session_id)

    def launch_pending(self, launch_id: str | None = None) -> bool:
        return self.core.launch_pending(launch_id)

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
        return self.core.launch_direct(item)

    def reject_foreign_launches(self) -> None:
        self.core.reject_foreign_launches()

    # --- New sessions from attach, and settles ----------------------------------

    def start_new(self, workspace: str) -> NewStart:
        """Start agy in `workspace` with no first prompt, for `attach --new`.
        There is no trust check: agy makes no conversation and runs nothing
        before the first message, and the user can answer the trust prompt
        (H-1 and H-2 in the attach new harness spec)."""
        reason = self.core.refusal(workspace, None)
        if reason is not None:
            return NewStart(reason=reason)
        name = NEW_PREFIX + secrets.token_hex(4)
        try:
            self.tmux.new(name, workspace, self._env(), [self.agy, *self.agy_args])
            pid = self.tmux.sessions().get(name)
        except TmuxError as exc:
            return NewStart(reason=str(exc))
        if pid is None:
            return NewStart(reason="agy exited at its start")
        log.info("agy: started %s in %s", name, workspace)
        return NewStart(Live(pid, True, name), handle=name)

    def settle(
        self, live: Live | None, session_id: str | None = None, new: bool = False
    ) -> Settled:
        """Settle the tmux session of `live` when its attach ends (see
        `finish`). With None, settle each tmux session of the driver that is
        at least `EMPTY_JOB_AGE` seconds old (see `settle_all`)."""
        if live is None:
            self.settle_all(EMPTY_JOB_AGE)
            return Settled()
        if live.pid is None:
            return Settled()
        return self.finish(live.pid)

    # --- The primitives of attach ----------------------------------------------

    def local(self, state: State) -> dict[str, Live]:
        return self.live()

    def local_copies(self) -> set[str]:
        return self.adapter.conversation_ids()

    def resume_attach(self, session_id: str, home: str | None) -> Live | str | None:
        """Resume the session in tmux. Do not wait for agy: the user sees the
        pane at once, and can answer a prompt of agy."""
        if not self.resume(session_id, None, home, wait=False):
            return None
        name = session_name(session_id)
        return Live(self.tmux.sessions().get(name), True, name)

    def attach_argv(self, session_id: str | None, live: Live) -> AttachCommand:
        # Before a settle, the tmux session of the pane can have the name of
        # the conversation before `/clear`.
        name = live.handle or session_name(session_id or "")
        shown = session_id[:8] if session_id is not None else name
        return AttachCommand(self.tmux.attach_argv(name), f"tmux attach to {shown}")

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

    def settle_all(self, min_age: float) -> None:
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
    return (
        f"agy does not trust {workspace}; check the workspace, then run "
        f'"hyperspace trust {shlex.quote(workspace)}"'
    )


@dataclass
class _PluginCheck:
    """The check of the agy plugin for a driver that a test makes: install
    the plugin in `plugin_dir` of the driver, if it has one."""

    driver: AgyDriver

    def install(self, client: str, force: bool) -> str:
        assert self.driver.plugin_dir is not None
        return agy_install.ensure(
            self.driver.agy, self.driver.plugin_dir, client, force=force
        )

    def check(self, client: str | None) -> bool:
        return agy_install.check(self.driver.agy, self.driver.plugin_dir, client)
