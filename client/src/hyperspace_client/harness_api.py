"""The interface between the client and a harness plugin. See "The
registry" and "Parts" in the harness plugins spec.

A harness plugin is a distribution that registers a `Harness` object in the
entry point group `hyperspace.harnesses`. The client loads it with
`registry`. A part of a harness is a factory that takes a `HarnessContext`.
Only `files` is necessary. The client refuses an operation that needs a part
that the plugin does not give.

Version 2 of the interface is that of phase 2 of the harness plugins plan.
Its `hooks` part translates the hook payloads of the harness into the events
of `HookEvent`, and `hook_core` does the work of each event. Its `driver`,
`sync` and `backfill` parts wrap the code of the built-in harnesses. Later
phases change them and increment `API_VERSION`.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import quote, unquote

from hyperspace_client.kits.locks import holders, parse_locks
from hyperspace_client.kits.process import child_env, process_start, started_at
from hyperspace_client.kits.tmux import (
    SOCKET,
    SOCKET_ENV,
    TMUX_CONF,
    Pane,
    Tmux,
    TmuxError,
    tmux_config,
)

if TYPE_CHECKING:
    from hyperspace_client.config import Config
    from hyperspace_client.launch_common import Detach, DirectLaunch
    from hyperspace_client.state import State
    from hyperspace_client.sync import Context
    from hyperspace_protocol import LaunchRequest

# The kits that this module re-exports (see "Drivers" in the harness plugins
# spec).
__all__ = [
    "SOCKET",
    "SOCKET_ENV",
    "TMUX_CONF",
    "Pane",
    "Tmux",
    "TmuxError",
    "child_env",
    "holders",
    "parse_locks",
    "process_start",
    "started_at",
    "tmux_config",
]

# The version of this interface. The client uses a plugin only if its
# `api_version` is equal.
API_VERSION = 2

FileKind = Literal["log", "blob"]
# The suffix that the client adds to the name of a local copy that it moves
# aside. The time in nanoseconds follows the suffix. Discovery skips such
# files.
SURRENDERED = ".hyperspace-surrendered-"

# Characters that a session file path segment can hold without encoding. See
# validate_file_path in hyperspace-protocol.
_SAFE = "._@+=,~-"


def encode_segment(segment: str) -> str:
    """Percent-encode a local file name for use in a session file path."""
    return quote(segment, safe=_SAFE)


def decode_segment(segment: str) -> str:
    return unquote(segment)


def aside_path(path: Path, stamp: int) -> Path:
    """The name of `path` after a move aside at `stamp`."""
    return path.with_name(f"{path.name}{SURRENDERED}{stamp}")


@dataclass(frozen=True)
class LocalSession:
    harness: str
    session_id: str
    transcript: Path


@dataclass(frozen=True)
class LocalFile:
    rel_path: str
    kind: FileKind
    path: Path


class Adapter(Protocol):
    harness: str

    def discover(self) -> list[LocalSession]:
        """The sessions on this host."""
        ...

    def session_for_transcript(self, path: Path) -> LocalSession | None: ...

    def files(self, session: LocalSession, metadata: dict[str, Any]) -> list[LocalFile]:
        """The local files of a session, with their session file paths."""
        ...

    def commit_boundary(self, rel_path: str, data: bytes) -> int:
        """The number of leading bytes of `data` that are safe to upload: for
        a log of records, up to the end of the last complete record."""
        ...

    def activity(self, rel_path: str, data: bytes) -> int:
        """The number of activity records in `data`."""
        ...

    def update_metadata(
        self, metadata: dict[str, Any], rel_path: str, data: bytes
    ) -> dict[str, Any]:
        """Return `metadata` updated with the records in `data`. Keys that
        start with `_` are for the adapter and are not sent to the server."""
        ...

    def session_metadata(self, session: LocalSession) -> dict[str, Any]:
        """Metadata from files that are not logs of the session, for example
        a title that the harness keeps in another file."""
        ...

    def first_cwd(self, session: LocalSession) -> str | None:
        """The working directory of the session's first record, if known."""
        ...

    def is_stub(self, session: LocalSession) -> bool:
        """True if the transcript holds no conversation, only records that
        name it. The client does not start the backup of such a session."""
        ...

    def sync_workspace(self, session_id: str, recorded: str | None) -> str | None:
        """The workspace of a session for a sync, if the adapter finds it in
        the harness's own data. None: the client selects it from the working
        directory of the hook, `recorded` (the workspace in the client
        state) and `first_cwd`."""
        ...

    def excerpt(self, transcript: Path) -> str | None:
        """The end of the last reply of the agent in the main log, for the
        status write at the end of a turn, or None."""
        ...


class RestoreRefused(Exception):
    """A restore that must stop before it changes local files. The message
    tells the user what to do."""


class HarnessRestore(Protocol):
    """The part of a restore that only the adapter knows, for example a
    file that it makes from the restored files. The restore calls `commit`
    after it writes the files and before it takes the lease, `rollback` if
    the lease request fails, and `done` after the lease request succeeds."""

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def done(self) -> None: ...


class Restorer(Adapter, Protocol):
    """An adapter that can restore and resume a session."""

    # The session file path of the main log.
    transcript_rel: str
    # True if a restore of a session also restores its child sessions.
    restores_children: bool
    # The text of a refusal to restore a stub (see `is_stub_data`): what the
    # session id probably is, and where its conversation probably is.
    stub_reason: str

    def is_running(self, session_id: str) -> bool: ...

    def find_transcripts(self, session_id: str) -> list[Path]:
        """The resumable local copies of the main log."""
        ...

    def restore_target(self, session_id: str, workspace: str) -> Path:
        """The local path of the main log after a restore into `workspace`."""
        ...

    def restore_path(self, target: Path, rel_path: str) -> Path | None:
        """The local path of a session file, for a session whose main log is
        at `target`. None for a file that the adapter does not restore. The
        path comes from the server: the adapter checks it."""
        ...

    def is_tool_result(self, rel_path: str) -> bool:
        """True for a file that `restore --no-tool-results` skips."""
        ...

    def source_tool_results(
        self, config_dir: str, workspace: str, session_id: str
    ) -> str | None:
        """The directory of the tool results of a session that ran in
        `workspace` on a host whose harness config directory is
        `config_dir`, or None. The arrival notice names it."""
        ...

    def is_stub_data(self, data: bytes) -> bool:
        """True if the main log holds no conversation (see `is_stub`)."""
        ...

    def prepare_restore(
        self, session_id: str, workspace: str, files: dict[str, bytes], force: bool
    ) -> HarnessRestore | None:
        """Prepare the adapter's part of a restore, from the downloaded
        files. Raise `RestoreRefused` to stop the restore."""
        ...

    def arrival_paths(self, target: Path) -> dict[str, str]:
        """The local paths that the arrival record holds for the notice."""
        ...

    def resume_argv(self, session_id: str) -> list[str]:
        """The command that resumes the session in its workspace."""
        ...

    # The logs that a fork takes from the same branch as the main log. A fork
    # takes all other logs from their active generation.
    branch_logs: tuple[str, ...]

    def fork_log(self, rel_path: str, data: bytes, old_id: str, new_id: str) -> bytes:
        """The content of a log of session `old_id` in its fork `new_id`.
        Raise `RestoreRefused` to stop the fork."""
        ...

    def fork_metadata(self, source: dict[str, Any]) -> dict[str, Any]:
        """The metadata that a fork takes from the server metadata of its
        source, for data that the files of the fork do not give."""
        ...

    def server_metadata(self, metadata: dict[str, Any]) -> dict[str, Any]:
        """The keys of `metadata` that go to the server."""
        ...

    def transcript_index(self) -> dict[str, list[Path]]:
        """The resumable local copies of the main logs, by session id."""
        ...

    def local_children(self, session_id: str) -> list[str]:
        """The child sessions of a session that have a resumable local copy.
        Empty if `restores_children` is False."""
        ...

    def backup_workspace(self, session: LocalSession, recorded: str | None) -> str:
        """Return the workspace for the sync before a surrender. `recorded`
        is the workspace in the client state."""
        ...

    def prepare_send(self, session_id: str) -> None:
        """Read the harness state again before the backup for a surrender.
        This makes the files that the adapter derives from it complete."""
        ...

    def move_aside(self, transcript: Path, state: State) -> list[tuple[Path, Path]]:
        """Rename the local copy whose main log is `transcript`, so that the
        harness cannot resume it, and forget its cursors. Return each old and
        new path; the first pair is the copy to show to the user."""
        ...


# The largest main log that can be a stub (see `Adapter.is_stub`). A fork
# reads a main log up to this size to check it.
STUB_MAX = 64 * 1024


@dataclass(frozen=True)
class LocalRun:
    """The local state of a session on this host, for `hyperspace attach`."""

    # "running": a live process that the driver manages; "stopped": a
    # managed session with no live process; "terminal": a live process that
    # the driver does not manage.
    kind: str
    # The name that the attach command of the driver takes.
    short: str | None = None
    pid: int | None = None


class ConfigError(Exception):
    """The client is not configured, or the configuration is not valid. A
    `Setting.check` raises it for a value that is not valid."""


# The kinds of the value of a `Setting`. "text": a string. "list": a list of
# strings; in the environment, a JSON list. "minutes": a whole number >= 0.
# "flag": true or false; in the environment, also 1 or 0.
SettingKind = Literal["text", "list", "minutes", "flag"]


@dataclass(frozen=True)
class Setting:
    """A setting of a harness. See "Settings" in the harness plugins spec.
    Its value comes from the variable `HYPERSPACE_<NAME>_<SETTING>`, then
    from the table `[harness.<name>]` of config.toml."""

    name: str
    kind: SettingKind
    default: Any
    # Return the value, or raise ConfigError. The second argument is the
    # name of the value, for the message.
    check: Callable[[Any, str], Any] | None = None
    # Names of the setting from before the tables: keys at the top level of
    # config.toml, and variables. A variable comes before the table, and the
    # table before a key.
    aliases: tuple[str, ...] = ()
    env_aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class HarnessContext:
    """What each part of a harness gets: the client configuration, the
    state directory of the client, a logger, and the values of the
    harness's settings by name."""

    config: Config
    state_dir: Path
    log: logging.Logger
    settings: Mapping[str, Any] = field(default_factory=dict[str, Any])


@dataclass(frozen=True)
class Current:
    """The session that runs this command, from the environment of the
    command."""

    # The value of the variable, not yet checked.
    session_id: str
    # The variable that gave the session id, for error messages.
    variable: str
    # True if a variable shows that the harness started this command
    # itself, not only an ancestor of it.
    direct: bool = False


# The kinds of `HookEvent`. See "Hook events" in the harness plugins spec.
HookKind = Literal[
    "SessionStart",
    "TurnStart",
    "Activity",
    "AskStart",
    "AskEnd",
    "TurnEnd",
    "Compact",
    "ChildStart",
    "ChildEnd",
    "SessionEnd",
    "Notices",
    "Other",
]


@dataclass(frozen=True)
class LaunchLinks:
    """The links of a session that a launch started: the launch id, the
    parent session and the origin session. A direct launch has no launch
    id."""

    launch: str | None
    parent: str | None = None
    origin: str | None = None


@dataclass(frozen=True)
class HarnessProcess:
    """A process of the harness: its pid and its start time
    (`launch_common.process_start`). A different start time is a different
    process with the same pid."""

    pid: int
    started: str


@dataclass(frozen=True)
class HookEvent:
    """One event of the hook vocabulary, from `Hooks.translate`. The fields
    after `process` apply only to the kinds that their comments name."""

    kind: HookKind
    # The name of the harness's own hook event, for the sync and the log.
    name: str
    # The session whose log the process of the hook writes.
    session: LocalSession
    # The working directory of the agent, if the payload gives it.
    cwd: str | None = None
    # True for an event of a subagent in the session of its parent. It does
    # not change the status.
    subagent: bool = False
    # False if the plugin does not know which session the process writes.
    # Then the core writes no status and shows no status notice. The backup
    # and the lease checks use `session`.
    known: bool = True
    # The harness process that runs the session, if the plugin knows it. At
    # a SessionStart, the session gets the project that `attach --new` saved
    # for this process.
    process: HarnessProcess | None = None
    # SessionStart: "startup", "resume", "clear", "compact", ...
    source: str | None = None
    # SessionStart: the links of a launch, if a launch started this session.
    launch: LaunchLinks | None = None
    # TurnStart: False for a prompt that is not from the user, for example
    # a message, a task notification or a wake.
    by_user: bool = True
    prompt: str | None = None
    # TurnStart, for a harness whose `resume_event` is "TurnStart": True for
    # the first turn of a process that resumed the session.
    resumed: bool = False
    # Activity and AskStart: the tool, if a tool call caused the event.
    tool: str | None = None
    # AskStart: what the agent asks for.
    ask: Literal["question", "permission"] | None = None
    # TurnEnd: True if background work remains that can start a turn.
    pending: bool = False
    # Compact.
    phase: Literal["pre", "post"] | None = None
    # ChildStart and ChildEnd.
    child_id: str | None = None
    # SessionEnd.
    reason: str | None = None


@dataclass(frozen=True)
class Reply:
    """What the core gives the harness for a hook call: text for the agent,
    or the reason to block the prompt."""

    context: tuple[str, ...] = ()
    block: str | None = None

    def add(self, other: Reply | None) -> Reply:
        if other is None:
            return self
        return Reply((*self.context, *other.context), other.block or self.block)


@dataclass(frozen=True)
class HookKit:
    """What `Hooks.extra` gets: the open client state, and the start of a
    detached `hyperspace` command."""

    state: State
    start: Detach


class Hooks(Protocol):
    """The `hooks` part: the translation of the harness's hook payloads into
    events, and of the core's reply into the output that the harness
    reads. See "Hook events" in the harness plugins spec."""

    # The event at which the harness shows a resume. "SessionStart": a
    # SessionStart with source "resume"; the core checks the lease at each
    # prompt. "TurnStart": the harness runs no SessionStart at a resume;
    # `translate` sets `resumed` on the first turn of each process, and the
    # core checks the lease there, before other work.
    resume_event: Literal["SessionStart", "TurnStart"]
    # True if the sync takes the working directory of the hook for the
    # workspace of the session. False if the adapter finds the workspace
    # itself (`Adapter.sync_workspace`).
    sync_cwd: bool

    def translate(
        self, payload: dict[str, Any], env: Mapping[str, str], notices: bool
    ) -> list[HookEvent]:
        """The events of one hook call with the JSON `payload`. `notices` is
        the `--notices` option of `hyperspace hook`. It does not write the
        client state."""
        ...

    def render(self, event: HookEvent, reply: Reply) -> str:
        """The output for the harness: the reply of the core to `event`, the
        last event that the core did."""
        ...

    def extra(
        self,
        events: list[HookEvent],
        reply: Reply,
        payload: dict[str, Any],
        kit: HookKit,
    ) -> Reply | None:
        """Work of the harness that the vocabulary does not have. The core
        calls it after the work of the events, also after a block (see
        `reply`)."""
        ...

    def start_notice(self, event: HookEvent, state: State, host: str) -> str | None:
        """The notice at a SessionStart about the place of the session, for
        example an arrival from a teleport, or None."""
        ...


class Tail(Protocol):
    """The `tail` part: how `hyperspace tail` reads a session."""

    # The session file path of the log that `tail` reads.
    log: str

    def prompts(self, data: bytes) -> int:
        """The number of user prompts in `data`, a part of the log."""
        ...

    def format_tail(self, data: bytes, turns: int) -> str:
        """The last `turns` turns of `data`, for persons."""
        ...


class Integration(Protocol):
    """The `integration` part: the plugin of Hyperspace in the harness."""

    def install(self, client: str, force: bool) -> str:
        """Install or update the plugin for client version `client`. With
        `force`, also if the user disabled it. Return what was done. Raise
        OSError if the harness fails."""
        ...


class SyncSteps(Protocol):
    """The `sync` part of interface version 2: the work of a harness before
    a sweep and after the sync of one session."""

    def before_sweep(self, ctx: Context) -> None:
        """Work before the sweep syncs the sessions of this harness. An error
        of one session must not stop it."""
        ...

    def after_sync(self, ctx: Context, session: LocalSession) -> None:
        """Work after a sync of `session`. The caller holds its sync lock."""
        ...


@dataclass(frozen=True)
class Candidate:
    """A session that the backfill can message."""

    session: LocalSession
    workspace: str
    modified: float
    title: str


@dataclass
class Selection:
    candidates: list[Candidate] = field(default_factory=list[Candidate])
    skipped: Counter[str] = field(default_factory=Counter[str])


class Backfill(Protocol):
    """The `backfill` part: `hyperspace backfill-status`, which asks each
    older session to set its own status."""

    def select(
        self,
        ctx: Context,
        since: float,
        now: float,
        *,
        retry: bool,
        limit: int | None,
        excluded: Callable[[str], bool],
    ) -> Selection:
        """The sessions on this host, newest first, that changed in the last
        `since` seconds and that the backfill can message."""
        ...

    def run(
        self,
        ctx: Context,
        candidates: list[Candidate],
        *,
        rate: float,
        timeout: float,
        report: Callable[[str], None],
    ) -> Counter[str]:
        """Message each candidate, with at most `rate` starts each hour."""
        ...


@dataclass(frozen=True)
class DriverOptions:
    """How a command uses a driver. None, and False, keep the default of the
    driver."""

    # The workspace for a session that has no workspace of its own.
    workspace: str = ""
    max_sessions: int | None = None
    launches: bool | Literal["own"] | None = None
    stay: bool = False
    resume_held: bool = False
    # The driver runs in a launcher: it uses the idle stop of the
    # configuration, and keeps the plugin of the harness up to date.
    launcher: bool = False
    # The driver runs for `attach`: a start can ask the user a question on
    # this terminal.
    interactive: bool = False
    # For `run_alone` only: stop after this many seconds with no live
    # session (None: never), the work before each tick, the check for a
    # launcher that waits for the host lock, and the version of the client.
    idle_exit: float | None = None
    before_tick: Callable[[], None] | None = None
    takeover: Callable[[], bool] | None = None
    version: str | None = None


class Driver(Protocol):
    """A driver of interface version 2, as the core uses it."""

    max_sessions: int

    @property
    def harness(self) -> str: ...

    @property
    def config_dir(self) -> Path: ...

    def tick(self) -> list[str]:
        """One tick of the driver in a launcher. Return the live sessions."""
        ...

    def final_heartbeat(self) -> None: ...

    def launch_pending(self, launch_id: str | None = None) -> bool:
        """Start the pending launches of this host, or only `launch_id`.
        Return True if the cap on processes held a launch."""
        ...

    def launch_direct(self, item: LaunchRequest) -> DirectLaunch:
        """Start a session with no launch record."""
        ...


class DriverPart(Protocol):
    """The `driver` part of interface version 2."""

    # The harness config directory: the name of the host lock of the
    # launcher, and the source of the heartbeat.
    config_dir: Path
    # The main loop of a launcher with only this harness, if the driver has
    # its own. Return the exit code of the launcher.
    run_alone: Callable[[Context, DriverOptions], int] | None
    # `launcher --close-job`: close a background job after its process
    # exits, if the harness has background jobs.
    close_job: Callable[[Context, str], None] | None

    def unavailable(self) -> str | None:
        """Why this host cannot run the harness now, or None."""
        ...

    def direct_unavailable(self) -> str | None:
        """Why a direct launch cannot start on this host, or None if the
        driver can try it."""
        ...

    def make(self, ctx: Context, options: DriverOptions) -> Driver:
        """A driver for a command. `ctx.adapter` is the adapter of this
        harness."""
        ...

    def heartbeat(self, ctx: Context, session_id: str, event: str) -> None:
        """Send a heartbeat at once after the sync of a hook `event`
        (SessionStart or SessionEnd), if the hooks of the harness do not
        send it themselves."""
        ...


@dataclass(frozen=True)
class Vocabulary:
    """The words of the session brief and of the skills for a harness. See
    "Integration" in the harness plugins spec."""

    # The question tool of the agent.
    ask_tool: str
    # The verb for the use of a skill, in lowercase: "load", "read".
    skill_verb: str
    # Where a local event comes from, after "comes from inside".
    local_events: str
    # More items of the brief's list, if any.
    brief_lines: tuple[str, ...] = ()
    # The notes of the harness in the skills, by the key of their field
    # (see `guidance`). Each note names the harness, because the skills
    # serve all harnesses.
    skill_notes: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True)
class Harness:
    """A harness plugin. The name of its entry point is `name`."""

    api_version: int
    # The harness name of the protocol.
    name: str
    # The name for persons, for example in the list of `attach`.
    display_name: str
    files: Callable[[HarnessContext], Adapter]
    # The settings of the harness (see `Setting`).
    settings: tuple[Setting, ...] = ()
    # The name of the harness's program in messages, for example in "this
    # host is at its limit of 10 <noun> processes". "": `display_name`.
    noun: str = ""
    # The variables of a session that a process of the harness gets. The
    # child environment of a harness process has none of them.
    session_vars: tuple[str, ...] = ()
    # The session that runs this command, from its environment, or None.
    current_session: Callable[[Mapping[str, str]], Current | None] | None = None
    # The session whose log the process of this command writes, from the id
    # of `current_session` after the core checked it. None if it is not
    # known. With no function, it is the same id. `state` is the client
    # state if the command has it open.
    resolve_current: Callable[[str, State | None], str | None] | None = None
    # The words of the brief. None: the harness gets no brief.
    vocabulary: Vocabulary | None = None
    restorer: Callable[[HarnessContext], Restorer] | None = None
    hooks: Callable[[HarnessContext], Hooks] | None = None
    driver: Callable[[HarnessContext], DriverPart] | None = None
    integration: Callable[[HarnessContext], Integration] | None = None
    tail: Callable[[HarnessContext], Tail] | None = None
    sync: Callable[[HarnessContext], SyncSteps] | None = None
    backfill: Callable[[HarnessContext], Backfill] | None = None

    @property
    def process_noun(self) -> str:
        return self.noun or self.display_name


class MissingPart(Exception):
    """An operation needs a part that the plugin of the harness does not
    give."""

    def __init__(self, harness: str, part: str) -> None:
        super().__init__(f"the plugin of harness {harness} has no {part} part")
        self.harness = harness
        self.part = part


def require[T](
    harness: Harness, name: str, factory: Callable[[HarnessContext], T] | None
) -> Callable[[HarnessContext], T]:
    """`factory`, the part `name` of `harness`. Raise MissingPart if the
    plugin does not give it."""
    if factory is None:
        raise MissingPart(harness.name, name)
    return factory
