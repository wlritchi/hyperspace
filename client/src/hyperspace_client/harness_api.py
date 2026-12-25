"""The interface between the client and a harness plugin. See "The
registry" and "Parts" in the harness plugins spec.

A harness plugin is a distribution that registers a `Harness` object in the
entry point group `hyperspace.harnesses`. The client loads it with
`registry`. A part of a harness is a factory that takes a `HarnessContext`.
Only `files` is necessary. The client refuses an operation that needs a part
that the plugin does not give.

This is version 16 of the interface (`API_VERSION`). The `hooks` part
translates the hook payloads of the harness into the events of `HookEvent`,
and `hook_core` does the work of each event. The `driver` part gives the
primitives of "Drivers" in the spec, and `drivers` does the work of each
tick of the launcher. A driver with no hooks gives the state of its
sessions to the core with a `TickKit` (see the observed sessions spec). The
`search` part extracts the text of the logs for the transcript search (see
the transcript search spec). The `trust` part reads and writes the trust of a
workspace (see the workspace trust spec).
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import quote, unquote

from hyperspace_client.kits.locks import holders, parse_locks
from hyperspace_client.kits.locks import unavailable as locks_unavailable
from hyperspace_client.kits.plugin_dir import cli_path
from hyperspace_client.kits.plugin_dir import version as plugin_version
from hyperspace_client.kits.process import (
    ancestors,
    child_env,
    process_start,
    session_vars,
    started_at,
)
from hyperspace_client.kits.statusline import StatusLine, shorten
from hyperspace_client.kits.tmux import (
    SOCKET,
    SOCKET_ENV,
    TMUX_CONF,
    Pane,
    Tmux,
    TmuxError,
    tmux_config,
)
from hyperspace_client.kits.trust import (
    linked_worktree_of,
    main_checkout,
    replace_file,
)
from hyperspace_protocol import MAX_PASSAGE, PassageRole

if TYPE_CHECKING:
    from hyperspace_client.config import Config
    from hyperspace_client.launch_common import Detach
    from hyperspace_client.state import State
    from hyperspace_client.sync import Context
    from hyperspace_protocol import Launch, LaunchRequest, Passage, UnclosedSession

# The kits that this module re-exports (see "Drivers" in the harness plugins
# spec).
__all__ = [
    "SOCKET",
    "SOCKET_ENV",
    "TMUX_CONF",
    "Pane",
    "StatusLine",
    "Tmux",
    "TmuxError",
    "ancestors",
    "child_env",
    "cli_path",
    "holders",
    "linked_worktree_of",
    "locks_unavailable",
    "main_checkout",
    "make_passage",
    "parse_locks",
    "plugin_version",
    "process_start",
    "record_lines",
    "replace_file",
    "session_vars",
    "shorten",
    "started_at",
    "tmux_config",
]

# The version of this interface. The client uses a plugin only if its
# `api_version` is equal.
API_VERSION = 16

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


def render_skills() -> dict[str, str]:
    """The text of each Hyperspace skill, by name, with the words of each
    registered harness. A plugin that installs the skills into its harness
    renders them at its install (see "Integration" in the harness plugins
    spec)."""
    # A local import: `guidance` imports this module through `registry`.
    from hyperspace_client import guidance, registry

    return guidance.render_all(registry.harnesses())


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

    def read(self, file: LocalFile) -> bytes | None:
        """The bytes of a session file, if they are not the bytes of the
        file on disk, for example for a compressed file. None: the sync
        reads the file on disk, in parts."""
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

    def depends_on(self, metadata: dict[str, Any]) -> list[str]:
        """Other sessions of the harness whose files the harness reads to
        resume this session, from the metadata of this session. A restore
        restores them first if this host has no copy, and a teleport does not
        move them aside while this session is here."""
        ...


class RestoreRefused(Exception):
    """A restore that must stop before it changes local files. The message
    tells the user what to do."""


class LivenessUnknown(OSError):
    """`is_running` cannot tell if a process on this host has the session
    loaded, for example because the locks of the host cannot be read. A
    caller that changes the files of the session acts as for a running
    session: it does not change them."""


class HarnessRestore(Protocol):
    """The part of a restore that only the adapter knows, for example a
    file that it makes from the restored files. The restore calls `commit`
    after it writes the files and before it takes the lease, `rollback` if
    the lease request fails, and `done` after the lease request succeeds."""

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def done(self) -> None: ...


@dataclass(frozen=True)
class Fork:
    """A fork of session `old_id` as `new_id`. `paths` are the session file
    paths of the source on the server, and `main` is its main log."""

    old_id: str
    new_id: str
    main: str
    paths: tuple[str, ...]


class Restorer(Adapter, Protocol):
    """An adapter that can restore and resume a session."""

    def main_log(self, paths: Sequence[str]) -> str | None:
        """The session file path of the main log, from the session file paths
        of the session on the server. None if `paths` has no main log."""
        ...

    # True if a restore of a session also restores its child sessions.
    restores_children: bool
    # The text of a refusal to restore a stub (see `is_stub_data`): what the
    # session id probably is, and where its conversation probably is.
    stub_reason: str

    def is_running(self, session_id: str) -> bool:
        """True if a process on this host has the session loaded. Raise
        `LivenessUnknown` if the adapter cannot tell."""
        ...

    def find_transcripts(self, session_id: str) -> list[Path]:
        """The resumable local copies of the main log."""
        ...

    def other_copies(
        self, session_id: str, target: Path, paths: Sequence[str]
    ) -> list[Path]:
        """The main logs of the local copies that a restore to `target` must
        not keep. The restore refuses if there is one, and with --force it
        moves each aside with `move_aside`. `paths` are the session file
        paths of the session on the server. A local file at its restore
        path is not such a copy: the restore compares it with the backup."""
        ...

    def restore_target(self, session_id: str, workspace: str, main: str) -> Path:
        """The local path of the main log `main` (a session file path) after
        a restore into `workspace`. Raise `RestoreRefused` if `main` is not
        a path of the session."""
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

    def after_restore(self, session_id: str, workspace: str) -> None:
        """Work in the harness after the restore wrote the files and took the
        lease, for example a change of the directory of the session. Raise
        OSError if it fails: the restore stays done."""
        ...

    def resume_argv(self, session_id: str) -> list[str]:
        """The command that resumes the session in its workspace."""
        ...

    # The logs that a fork takes from the same branch as the main log. A fork
    # takes all other logs from their active generation.
    branch_logs: tuple[str, ...]

    def fork_path(self, rel_path: str, fork: Fork) -> str:
        """The session file path in the fork of the file `rel_path`. Raise
        `RestoreRefused` to stop the fork."""
        ...

    def fork_log(self, rel_path: str, data: bytes, fork: Fork) -> bytes:
        """The content in the fork of the log `rel_path` of the source.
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
        new path; the first pair is the copy to show to the user. The adapter
        can refuse with OSError, for example if a process has the session
        loaded, or `LivenessUnknown` if it cannot tell."""
        ...


# The largest main log that can be a stub (see `Adapter.is_stub`). A fork
# reads a main log up to this size to check it.
STUB_MAX = 64 * 1024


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


class TickKit(Protocol):
    """What `Driver.maintain` gets: the operations of a driver that learns
    the state of its sessions at its tick, not from hooks. See "The tick
    kit" in the observed sessions spec. After `maintain` returns, the core
    starts one sync for each session that the driver gave to the kit."""

    def status(self, event: HookEvent) -> None:
        """Queue the status write that `event` causes, as for a hook. Give
        an event only for a change of the state of the session."""
        ...

    def end(self, session: LocalSession, note: str) -> None:
        """The session ended in the harness: queue an automatic `done` with
        `note`, if the session is not `done`."""
        ...

    def sync(self, session: LocalSession) -> None:
        """The files of the session changed."""
        ...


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

    def log(self, paths: Sequence[str]) -> str | None:
        """The session file path of the log that `tail` reads, from the
        paths of the session's logs on the server, or None."""
        ...

    def prompts(self, data: bytes) -> int:
        """The number of user prompts in `data`, a part of the log."""
        ...

    def format_tail(self, data: bytes, turns: int) -> str:
        """The last `turns` turns of `data`, for persons."""
        ...


class Search(Protocol):
    """The `search` part: the text of the logs for the transcript search."""

    # A name and a version of the extraction, for example "myharness/1".
    # A change of the extraction changes it, so that a backfill extracts the
    # text again.
    extractor: str

    def indexed(self, rel_path: str) -> bool:
        """True for a log whose text the search indexes."""
        ...

    def passages(self, data: bytes) -> list[Passage]:
        """The passages of the complete records in `data`, which starts at a
        record boundary, with offsets in `data`. A line that is not a
        complete record gives no passage."""
        ...


def record_lines(data: bytes) -> list[tuple[int, int, bytes]]:
    """The lines of `data` that are not empty, as (start, end, line), with
    the offsets of the line in `data`. A last line with no newline is not a
    complete record, and is not in the list."""
    out: list[tuple[int, int, bytes]] = []
    start = 0
    while True:
        end = data.find(b"\n", start)
        if end < 0:
            return out
        line = data[start:end]
        if line.strip():
            out.append((start, end + 1, line))
        start = end + 1


def make_passage(start: int, end: int, role: PassageRole, text: str) -> Passage | None:
    """A passage of `text` without the spaces at its ends, cut to
    `MAX_PASSAGE` bytes. None if the text is empty."""
    text = text.strip()
    if not text:
        return None
    raw = text.encode("utf-8", "replace")
    if len(raw) > MAX_PASSAGE:
        text = raw[: MAX_PASSAGE - 3].decode("utf-8", "ignore") + "…"
    else:
        text = raw.decode("utf-8")
    return {"start": start, "end": end, "role": role, "text": text}


class Integration(Protocol):
    """The `integration` part: the plugin of Hyperspace in the harness."""

    def install(self, client: str, force: bool) -> str:
        """Install or update the plugin for client version `client`. With
        `force`, also if the user disabled it. Return what was done. Raise
        OSError if the harness fails."""
        ...

    def check(self, client: str | None) -> bool:
        """Install or update the plugin for client version `client`, if the
        settings of the harness permit it (None: do not install). Return
        True if the plugin is installed and enabled. Raise OSError or
        ValueError if the harness fails."""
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
    # The driver runs in a launcher: it uses the idle stop of the settings.
    launcher: bool = False
    # The driver runs for `attach`: a start can ask the user a question on
    # this terminal.
    interactive: bool = False


@dataclass(frozen=True)
class Live:
    """A session that a process on this host runs, or a session of the
    driver with no live process (see "Drivers" in the harness plugins
    spec)."""

    pid: int | None = None
    # True if the driver started the process and can stop it. False: the
    # process runs in a terminal of the user.
    managed: bool = False
    # The name of the process for the driver, for example a background job
    # or a tmux session.
    handle: str | None = None
    # True for a session of the driver with no live process, for example a
    # stopped background job.
    stopped: bool = False

    @property
    def kind(self) -> str:
        """ "running", "stopped" or "terminal"."""
        if not self.managed:
            return "terminal"
        return "stopped" if self.stopped else "running"


@dataclass(frozen=True)
class Started:
    """The result of `Driver.launch`: the new session, else the reason of
    the failure. With neither, the harness can run a session that the driver
    cannot find: the launch must not start again."""

    session: str | None = None
    reason: str | None = None
    # The driver's name of the new process.
    handle: str | None = None
    # False if the program of the harness did not run, for example because
    # it is not on the PATH. A failed start that ran counts toward the
    # process cap for the rest of the tick.
    ran: bool = True


@dataclass(frozen=True)
class NewStart:
    """The result of `Driver.start_new`: the new process, else the reason of
    the failure. `session` is the new session, if the harness made it before
    its first message. The project that the user selected goes to
    `session`, else to the first session of the process `live.pid`. If
    both are None, the attach command itself starts the process. Then the
    project goes to the session that `find_session` finds during the
    attach, else to the session that `Driver.settle` gives."""

    live: Live | None = None
    session: str | None = None
    reason: str | None = None
    # The driver's name of the process, also after a failure.
    handle: str | None = None
    # The new session, if the process has one now, else None. `attach` calls
    # it from a different thread while the user is attached, with the state
    # of that thread.
    find_session: Callable[[State], str | None] | None = None

    @property
    def pid(self) -> int | None:
        return self.live.pid if self.live is not None else None


@dataclass(frozen=True)
class Settled:
    """The result of `Driver.settle`. `session` is the session of the
    process. `stopped` is True if the driver stopped the process because its
    session got no message."""

    session: str | None = None
    stopped: bool = False


@dataclass(frozen=True)
class AttachCommand:
    """The command that connects this terminal to a live session."""

    argv: list[str]
    # The command in messages, for example "tmux attach to <name>".
    label: str
    # True: run it in the workspace of the session, if that is a directory
    # here; else in the current directory.
    in_workspace: bool = False


@dataclass(frozen=True)
class AttachWords:
    """The words of `hyperspace attach` for the sessions of a harness."""

    # The local state of a session in the list: with a running managed
    # process, with a stopped one, and held with no process.
    running: str = "running"
    stopped: str = "stopped"
    no_process: str = "not running"
    # The message for a session that runs in a terminal of the user. It has
    # the fields `{sid}` and `{pid}`.
    terminal: str = (
        "{sid} runs in a terminal outside Hyperspace (pid {pid}); attach "
        "cannot connect to it"
    )
    # What the driver did when a new session got no message (`Settled`):
    # after a semicolon, and in a sentence ("..., so <ended>.").
    ended_note: str = "the process is stopped"
    ended: str = "the process is stopped"
    # "a session" of this harness, in "Starting a session in ...".
    a_session: str = "a session"
    # What a host needs to run the sessions of the harness, in "this host
    # cannot run <noun> sessions (<needs>)".
    needs: str = ""
    # False: attach does not restore the sessions of the harness, or move
    # them to another host.
    moves: bool = True


class Driver(Protocol):
    """A driver of interface version 3: the primitives of "Drivers" in the
    harness plugins spec. `drivers.Ticker` does each tick with them. The
    options of `DriverOptions` are attributes, so that a command or a test
    can change them."""

    ctx: Context
    interval: int
    stay: bool
    resume_held: bool
    launches: bool | Literal["own"]
    max_sessions: int
    # The idle time before the process of a `ready` session, or of a session
    # that waits for a message, stops. 0: no such stops.
    idle_stop: float
    workspace: str
    # True if the plugin of Hyperspace in the harness is active (see
    # `Integration.check`).
    plugin_active: bool
    sleep: Callable[[float], None]
    # Monotonic time, and the time since the epoch.
    clock: Callable[[], float]
    wall: Callable[[], float]

    @property
    def harness(self) -> str: ...

    @property
    def config_dir(self) -> Path: ...

    @property
    def restorer(self) -> Restorer | None:
        """The restorer of the held sessions, or None."""
        ...

    def context(self) -> Context:
        """`ctx` with the adapter of this harness."""
        ...

    def live(self) -> dict[str, Live]:
        """The sessions that a live process on this host can write, for the
        heartbeat. The tick calls it in the thread of `ctx.state`, so it can
        use `ctx.state`; `local` cannot."""
        ...

    def processes(self) -> int:
        """The number of processes of the harness on this host, for the
        cap."""
        ...

    def unclosed(self) -> list[UnclosedSession]:
        """The sessions that the driver did not close, with the reason, for
        the heartbeat."""
        ...

    def maintain(self, live: Mapping[str, Live], kit: TickKit, /) -> None:
        """The work of each tick that only this harness has, after the
        heartbeat. A driver with no hooks gives the state of its sessions
        with `kit`."""
        ...

    def idle_since(self, session_id: str, live: Live, /) -> float | None:
        """The time since the epoch at which the process of the session
        became idle, or None if it is not idle or must not stop."""
        ...

    def stop(self, session_id: str, live: Live, /) -> None:
        """Stop the process of the session, and keep the session."""
        ...

    def resume(
        self, session_id: str, prompt: str | None, home: str | None = None, /
    ) -> bool:
        """Give the session a process, with `prompt` as its first message.
        Start in `home` (the lease workspace) if it is here. Return True if
        the process started."""
        ...

    def launch(
        self, item: Launch | LaunchRequest, workspace: str, launch_id: str | None, /
    ) -> Started:
        """Start a new session with the prompt of `item`. `launch_id` is
        None for a direct launch."""
        ...

    def started(self, session_id: str, /) -> None:
        """The work after the core saved the links of a new session."""
        ...

    def local(self, state: State, /) -> dict[str, Live]:
        """For `attach`: the sessions of `live`, and the sessions of the
        driver with no live process. Attach calls it in a different thread,
        and a SQLite connection works only in the thread that opened it. Use
        `state`, not `ctx.state`, also in the code that `local` shares with
        `live`: give that code the state as an argument (see `follows`)."""
        ...

    def local_copies(self) -> set[str]:
        """For `attach`: the sessions with a local copy that a resume can
        start."""
        ...

    def resume_attach(self, session_id: str, home: str | None, /) -> Live | str | None:
        """For `attach`: resume the session with no prompt. Return the
        process to attach to, else the reason, or None if the reason is the
        last message that the driver logged for the session."""
        ...

    def attach_argv(self, session_id: str | None, live: Live, /) -> AttachCommand:
        """The command that connects this terminal to `live`. `session_id`
        is None for a new session."""
        ...

    def start_new(self, workspace: str, /) -> NewStart:
        """For `attach --new`: start a new session with no prompt."""
        ...

    def settle(
        self, live: Live | None, session_id: str | None = None, new: bool = False, /
    ) -> Settled:
        """After an attach to `live` ends, settle its process. With `new`,
        `live` and `session_id` are from `start_new`: stop the session if it
        got no message. With None, settle the old processes of `start_new`
        that an attach did not settle."""
        ...


def follows(state: State, harness: str, session_id: str, host: str) -> bool:
    """True if `host` follows the session: the client does not know of a
    different host that holds its lease (see "The host of a mirror" in the
    observed sessions spec). Give the `state` of the current thread: in
    `local`, its argument."""
    return state.session(harness, session_id).lease_host in (None, host)


def start_refusal(driver: Driver, workspace: str, prompt: str | None) -> str | None:
    """Why `driver` cannot start a session in `workspace` with the first
    message `prompt` now, or None: the rules of the core tick for a launch
    (launches on, the workspace, the process cap). With `prompt` None, the
    session gets no first message, as for `attach --new`."""
    # A local import: `drivers` imports this module.
    from hyperspace_client.drivers import Ticker

    return Ticker(driver).refusal(workspace, prompt)


class DriverPart(Protocol):
    """The `driver` part of interface version 3."""

    # The harness config directory: the name of the host lock of the
    # launcher, and the source of the heartbeat.
    config_dir: Path
    # `launcher --close-job`: close a background job after its process
    # exits, if the harness has background jobs.
    close_job: Callable[[Context, str], None] | None
    # Close a session in the harness after a `done` write of `hyperspace
    # done` or `hyperspace status done` on this host, within the time limit
    # in seconds. Return why the session is not closed, or None. It must be
    # idempotent. See "Close after done" in the observed sessions spec.
    close: Callable[[Context, str, float], str | None] | None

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


class Trust(Protocol):
    """The `trust` part: the trust of a workspace in the harness. See "The
    trust part" in the workspace trust spec. Each `workspace` is an
    absolute path."""

    # What the files of a trusted workspace can do. It completes the
    # sentence "A trusted workspace can direct the agent with its own
    # files:", and it names the files.
    effects: str

    def installed(self) -> bool:
        """True if the harness is installed on this host."""
        ...

    def trusts(self, workspace: str) -> bool:
        """True if the harness trusts `workspace`, or if `workspace` is a
        linked worktree of a main checkout that it trusts. Writes
        nothing."""
        ...

    def ensure(self, workspace: str) -> bool:
        """As `trusts`, but first write the trust of a linked worktree of a
        trusted main checkout if the harness needs that entry."""
        ...

    def grant(self, workspace: str) -> bool:
        """Trust `workspace`. Return False if the harness trusted it
        already. Raises OSError if the configuration cannot be written."""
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
    attach_words: AttachWords = AttachWords()
    restorer: Callable[[HarnessContext], Restorer] | None = None
    hooks: Callable[[HarnessContext], Hooks] | None = None
    driver: Callable[[HarnessContext], DriverPart] | None = None
    integration: Callable[[HarnessContext], Integration] | None = None
    tail: Callable[[HarnessContext], Tail] | None = None
    sync: Callable[[HarnessContext], SyncSteps] | None = None
    backfill: Callable[[HarnessContext], Backfill] | None = None
    search: Callable[[HarnessContext], Search] | None = None
    trust: Callable[[HarnessContext], Trust] | None = None
    # Why the sessions of the harness cannot be restored, moved or forked,
    # for a harness with no `restorer` part. "": the general refusal.
    no_restore: str = ""
    # Serve the native footer on stdin and stdout. Each read names the
    # displayed session, which can change while the process runs.
    statusline: Callable[[StatusLine], None] | None = None
    # Short names for models and extra names for the harness in the prompt editor.
    models: Mapping[str, str] = field(default_factory=dict[str, str])
    prompt_aliases: tuple[str, ...] = ()

    @property
    def process_noun(self) -> str:
        return self.noun or self.display_name


class MissingPart(Exception):
    """An operation needs a part that the plugin of the harness does not
    give."""

    def __init__(self, harness: str, part: str, message: str = "") -> None:
        super().__init__(
            message or f"the plugin of harness {harness} has no {part} part"
        )
        self.harness = harness
        self.part = part


def require[T](
    harness: Harness, name: str, factory: Callable[[HarnessContext], T] | None
) -> Callable[[HarnessContext], T]:
    """`factory`, the part `name` of `harness`. Raise MissingPart if the
    plugin does not give it."""
    if factory is None:
        message = harness.no_restore if name == "restorer" else ""
        raise MissingPart(harness.name, name, message)
    return factory
