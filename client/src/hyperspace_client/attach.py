"""`hyperspace attach`: a list of the open sessions of the account, and of
the recently done sessions. The user selects a session, and the terminal
connects to it in Claude Code, or in the driver's tmux server for an agy
session (see the attach spec and the agy sessions spec)."""

from __future__ import annotations

import curses
import fcntl
import json
import logging
import os
import pty
import re
import select
import shlex
import signal
import subprocess
import sys
import termios
import threading
import time
import tty
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from hyperspace_client import projects, typeahead
from hyperspace_client.api import ApiError
from hyperspace_client.harness_api import LocalRun, Restorer
from hyperspace_client.launch_common import DirectLaunch, process_start
from hyperspace_client.reach import Remote, Way, argv, new_argv, pin, workspace_ok
from hyperspace_client.state import State
from hyperspace_client.status import printable
from hyperspace_client.sync import Context
from hyperspace_client.teleport import TeleportError, restore
from hyperspace_client.typeahead import Choice, Question, directories
from hyperspace_protocol import ROOT, SessionSummary

log = logging.getLogger("hyperspace")

CLAUDE_CODE = "claude-code"
AGY = "agy"


# What attach uses of the two built-in drivers. Phase 3 of the harness
# plugins plan replaces these with the driver primitives of each harness.


class JobFiles(Restorer, Protocol):
    """The adapter of a harness whose sessions are background jobs."""

    def local_runs(
        self, continued_from: Mapping[str, Collection[str]] | None = None
    ) -> Mapping[str, LocalRun]: ...


class JobDriver(Protocol):
    """The driver of a harness whose sessions are background jobs."""

    def start_idle(self, workspace: str) -> DirectLaunch: ...

    def drop_empty(self, short: str, sid: str) -> bool: ...

    def drop_empty_jobs(self) -> None: ...

    def resume(self, sid: str, prompt: str | None, home: str | None = None) -> bool: ...


class Settled(Protocol):
    @property
    def session(self) -> str | None: ...

    @property
    def stopped(self) -> bool: ...


class NewStart(Protocol):
    @property
    def name(self) -> str | None: ...

    @property
    def pid(self) -> int | None: ...

    @property
    def reason(self) -> str | None: ...


class Live(Protocol):
    @property
    def pid(self) -> int: ...

    @property
    def managed(self) -> bool: ...

    @property
    def tmux_session(self) -> str | None: ...


class Tmux(Protocol):
    def sessions(self) -> dict[str, int]: ...

    def attach_argv(self, name: str) -> list[str]: ...


class Conversations(Protocol):
    def conversation_ids(self) -> set[str]: ...


class TmuxDriver(Protocol):
    """The driver of a harness whose sessions run in its tmux server."""

    @property
    def tmux(self) -> Tmux: ...

    @property
    def adapter(self) -> Conversations: ...

    def tmux_name(self, sid: str) -> str: ...

    def resume(
        self, sid: str, prompt: str | None, home: str | None = None, wait: bool = True
    ) -> bool: ...

    def finish(self, pid: int) -> Settled: ...

    def start_new(self, workspace: str) -> NewStart: ...

    def live(self) -> Mapping[str, Live]: ...

    def settle(self, min_age: float) -> None: ...


# The groups of the list, in their sequence.
HERE = "here"
BRING = "bring"
OTHER = "other"
GROUPS = (HERE, BRING, OTHER)
GROUP_TITLES = {
    HERE: "This host",
    BRING: "Ready to bring here",
    OTHER: "Other hosts",
}
# The heading of the recently done sessions, below the open sessions.
RECENT_TITLE = "Recently done"

# The action of a row (see "Actions" in the attach spec).
ATTACH = "attach"
TERMINAL = "terminal"
RESUME = "resume"
RESTORE = "restore"
BRING_HERE = "bring"
REMOTE = "remote"
CONFLICTED = "conflicted"

# Seconds between the starts of two reads of the list.
REFRESH = 10.0
# A read of the list that takes longer than this many seconds shows
# `REFRESHING` in the status line.
SLOW_LOAD = 1.0
# The wait for a key, in milliseconds. While a read of the list runs, the
# wait is short, so that its rows show soon after the read ends.
TICK = 1000
LOADING_TICK = 100
REFRESHING = "refreshing…"
# The state key of the last list from the server, for each server identity
# and filter: a JSON object with `sessions` and `hosts`.
SAVED_LIST = "attach_list:{}:{}"
# The longest wait for the job of a resume to show in the registry.
JOB_WAIT = 10.0
# The sort key and the cells of a row: session, status, where, age, title,
# note (`status_row` in the CLI).
Cells = tuple[int, float, list[str]]
# The most output that `run_on_terminal` keeps.
_MAX_OUTPUT = 64 * 1024
# The harnesses that `attach --new` can start, in the sequence of the
# harness question, with their names for the user.
HARNESS_NAMES = {CLAUDE_CODE: "Claude Code", AGY: "Antigravity CLI"}
# The state key of the harness that the user selected last for a new
# session.
LAST_HARNESS = "attach_new_harness"
# The local runs and the sessions with a local copy, of a harness that is
# not Claude Code.
Local = tuple[Mapping[str, LocalRun], Collection[str]]
# The escape sequences of a terminal: CSI, OSC and the short ones.
ESCAPES = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[ -/]*[0-~])"
)
# The colour of each status in the list, by status or by status and reason.
# Blue: the agent works or waits for an event. Yellow: the agent needs the
# user. A status that is not here has no colour.
STATUS_COLORS = {
    "working": "blue",
    "waiting": "blue",
    "ready": "yellow",
    "ready:idle": "green",
    "interrupted": "red",
    "stalled": "red",
    "done": "grey",
}
# The most characters of the status column.
STATUS_WIDTH = 24
# The state key of the expanded rows of the tree, for each host: a JSON list
# of session ids.
EXPANDED = "attach_expanded:{}"
# The statuses that a collapsed row counts in its summary: those whose
# colour tells the user to act.
ACT_COLORS = ("yellow", "red")


@dataclass(frozen=True)
class Row:
    summary: SessionSummary
    group: str
    action: str
    local: LocalRun | None = None
    # The host that holds the lease, or has a reservation for it, if that is
    # a different host.
    holder: str | None = None
    # The ways to attach on the holder (see the remote attach spec).
    remote: Remote | None = None

    @property
    def session_id(self) -> str:
        return self.summary["session_id"]

    @property
    def title(self) -> str:
        return self.summary["metadata"].get("title") or ""

    @property
    def harness(self) -> str:
        return self.summary["harness"]

    def local_label(self) -> str:
        """The local state of a row in the first group."""
        agy = self.harness == AGY
        if self.action == CONFLICTED:
            label = "conflicted"
        elif self.local is None:
            idle = "not running" if agy else "no job"
            label = idle if self.action == RESUME else "no local copy"
        elif self.local.kind == "running":
            label = "in tmux" if agy else "job running"
        elif self.local.kind == "stopped":
            label = "job stopped"
        else:
            label = f"in terminal (pid {self.local.pid})"
        if self.holder is not None:
            label += f"; stale: {self.holder} holds the lease"
        return label


def rows(
    sessions: Sequence[SessionSummary],
    local: Mapping[str, LocalRun],
    transcripts: Collection[str],
    host: str,
    remotes: Mapping[str, Remote] | None = None,
    others: Mapping[str, Local] | None = None,
) -> list[Row]:
    """The row of each session. `local` is `JobFiles.local_runs()`,
    `transcripts` the session ids with a local transcript, `remotes` the
    ways to reach each other host, and `others` the same as `local` and
    `transcripts` for each other harness."""
    out: list[Row] = []
    for s in sessions:
        sid = s["session_id"]
        state = s["state"]
        lease = state["lease"]
        holder = lease.get("host")
        runs, copies = local, transcripts
        if s["harness"] != CLAUDE_CODE:
            runs, copies = (others or {}).get(s["harness"], ({}, ()))
        run = runs.get(sid)
        mine = lease["state"] == "held" and holder == host
        free = lease["state"] == "free" or (
            lease["state"] == "reserved" and holder == host
        )
        other = holder if not mine and not free else None
        if run is not None or mine:
            group = HERE
        elif free:
            group = BRING
        else:
            group = OTHER
        if state["state"] == "conflicted":
            action = CONFLICTED
        elif run is not None and run.kind == "terminal":
            action = TERMINAL
        elif run is not None:
            action = ATTACH
        elif mine:
            action = RESUME if sid in copies else RESTORE
        elif free:
            action = BRING_HERE
        else:
            action = REMOTE
        remote = None
        if action == REMOTE and other is not None and remotes is not None:
            remote = remotes.get(other)
        out.append(Row(s, group, action, run, other, remote))
    return out


def recently_done(summary: SessionSummary) -> bool:
    """True for a row of the recently done sessions: a `done` session that
    is not the root row."""
    state = summary["state"]
    status = state.get("status")
    return (
        status is not None
        and status["status"] == "done"
        and not projects.is_root(state)
    )


def ordered(
    found: Sequence[Row],
    cells: Callable[[SessionSummary], Cells],
    by_time: bool = False,
) -> list[Row]:
    """The rows by group, and in each group in the sequence of `ls --open`.
    With `by_time`, the time of the last message comes before the status."""
    keys: dict[str, tuple[float, ...]] = {}
    for r in found:
        rank, when, _ = cells(r.summary)
        keys[r.session_id] = (when, rank) if by_time else (rank, when)
    return sorted(found, key=lambda r: (GROUPS.index(r.group), *keys[r.session_id]))


class _Collect(logging.Handler):
    """The messages of the log records about one session."""

    def __init__(self, sid: str) -> None:
        super().__init__(logging.INFO)
        self.prefix = f"{sid}: "
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if message.startswith(self.prefix):
            self.messages.append(message[len(self.prefix) :])


class Suspended(KeyboardInterrupt):
    """Ctrl+Z before Claude Code has the terminal. It cancels the action, as
    Ctrl+C does (see "Return to the list" in the attach spec)."""


def run_attach(argv: list[str], cwd: str) -> int:
    """Run `claude attach` in this terminal, in a process group of its own.
    That group gets the terminal, so Ctrl+C goes only to the command. After
    Claude Code sets raw mode, Ctrl+Z ends `claude attach` (attach spec, A-2).
    A Ctrl+Z before that stops the command. Then kill it, take the terminal
    back, and raise Suspended."""
    try:
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
    except (OSError, ValueError, termios.error):
        return subprocess.run(argv, cwd=cwd, check=False).returncode
    # This process is in the background while the command has the terminal.
    # The kernel stops a background process that changes the terminal.
    ttou = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(argv, cwd=cwd, process_group=0)
        with suppress(OSError):
            # The command can exit before this call.
            os.tcsetpgrp(fd, proc.pid)
        while True:
            _, status = os.waitpid(proc.pid, os.WUNTRACED)
            if not os.WIFSTOPPED(status):
                proc.returncode = os.waitstatus_to_exitcode(status)
                return proc.returncode
            if os.WSTOPSIG(status) in (signal.SIGTTIN, signal.SIGTTOU):
                # It used the terminal before this process gave it.
                os.tcsetpgrp(fd, proc.pid)
                os.killpg(proc.pid, signal.SIGCONT)
                continue
            raise Suspended
    finally:
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        os.tcsetpgrp(fd, os.getpgrp())
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        signal.signal(signal.SIGTTOU, ttou)


def on_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def run_on_terminal(
    argv: list[str],
    cwd: str,
    timeout: float,
    env: Mapping[str, str],
    stdin: int | None = None,
    stdout: int | None = None,
) -> tuple[int | None, str]:
    """Run `argv` on a pseudo-terminal that this terminal drives. Return its
    exit status (None after `timeout`) and its output. Wait for the process
    to exit, not for the end of the output: a daemon that the process starts
    can keep the pseudo-terminal open."""
    tty_in = sys.stdin.fileno() if stdin is None else stdin
    tty_out = sys.stdout.fileno() if stdout is None else stdout
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.chdir(cwd)
            os.execvpe(argv[0], argv, dict(env))
        finally:
            os._exit(127)
    try:
        size = fcntl.ioctl(tty_out, termios.TIOCGWINSZ, b"\0" * 8)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, size)
    except OSError:
        pass
    saved = termios.tcgetattr(tty_in)
    out = bytearray()
    code: int | None = None
    readable = True
    deadline = time.monotonic() + timeout

    def copy_output(wait: float) -> None:
        nonlocal readable
        while readable and select.select([fd], [], [], wait)[0]:
            try:
                data = os.read(fd, 4096)
            except OSError:
                data = b""
            if not data:
                readable = False
                return
            os.write(tty_out, data)
            out.extend(data[: max(0, _MAX_OUTPUT - len(out))])
            wait = 0

    tty.setraw(tty_in)
    try:
        while True:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                code = os.waitstatus_to_exitcode(status)
                copy_output(0)
                break
            if time.monotonic() >= deadline:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                break
            if select.select([tty_in], [], [], 0)[0]:
                data = os.read(tty_in, 1024)
                if data:
                    try:
                        os.write(fd, data)
                    except OSError:
                        pass
            copy_output(0.05)
            if not readable:
                time.sleep(0.05)
    finally:
        termios.tcsetattr(tty_in, termios.TCSADRAIN, saved)
        os.close(fd)
    return code, out.decode(errors="replace")


@dataclass
class Actions:
    """The actions of the rows. Each action runs in the normal terminal, not
    in curses, because it can ask questions and Claude Code takes the
    terminal."""

    ctx: Context
    adapter: JobFiles
    launcher: JobDriver
    claude: str
    # The directory of the command: the last choice for a workspace.
    cwd: str
    ask: Callable[[str], str] = input
    say: Callable[[str], None] = print
    choose: Callable[[Question], str | None] = typeahead.choose
    run: Callable[[list[str], str], int] = run_attach
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    # Remote attach: off, the kube context, and the way that the user
    # selected for a host in this run.
    no_remote: bool = False
    kube_context: str | None = None
    chosen: dict[str, Way] = field(default_factory=dict[str, Way])
    # The ways to reach each other host, for a new session.
    remotes: Callable[[], Mapping[str, Remote]] = dict
    # The agy driver, if this host can run agy.
    agy: TmuxDriver | None = None
    # The harnesses that `attach --new` can start on this host.
    harnesses: Sequence[str] = (CLAUDE_CODE,)

    def tell(self, text: str) -> None:
        """Write a line. Text from the server can hold escape sequences."""
        self.say(printable(text))

    def query(self, question: str) -> str:
        return self.ask(printable(question))

    def message(self, row: Row) -> str | None:
        """The message of a row whose action needs no terminal, else None."""
        sid = row.session_id
        if row.action == TERMINAL:
            assert row.local is not None
            if row.harness == AGY:
                return (
                    f"{sid[:8]} runs in a terminal outside Hyperspace (pid "
                    f"{row.local.pid}); attach cannot connect to it"
                )
            return (
                f"{sid[:8]} runs in a terminal (pid {row.local.pid}); "
                "Claude Code cannot attach to it"
            )
        if row.harness == AGY:
            return self._agy_message(row)
        if row.action == CONFLICTED:
            return (
                f"{sid[:8]} is conflicted: see `hyperspace show {sid}`; "
                "`hyperspace fork` continues one branch under a new id"
            )
        return None

    def _agy_message(self, row: Row) -> str | None:
        """The message of an agy row that attach cannot act on: Hyperspace
        does not restore agy sessions yet (see "Later parts" in the agy
        sessions spec)."""
        sid = row.session_id
        if row.action in (ATTACH, RESUME) and self.agy is None:
            return f"{sid[:8]}: this host cannot run agy sessions (agy or tmux)"
        if row.action in (RESTORE, BRING_HERE):
            return (
                f"{sid[:8]}: this host has no copy of the agy conversation, "
                "and Hyperspace cannot restore agy sessions"
            )
        if row.action == REMOTE and self.way(row) is None:
            return (
                f"{sid[:8]} runs on {row.holder}; agy sessions cannot move to "
                "another host"
            )
        return None

    def do(
        self, row: Row, action: Callable[[Row], str | None] | None = None
    ) -> str | None:
        """Do the action of a row, or `action`. Return a message for the list,
        or None."""
        try:
            return (action or self._do)(row)
        except (EOFError, KeyboardInterrupt):
            self.tell("")
            return "cancelled"
        except TeleportError as exc:
            return str(exc)
        except (ApiError, httpx.HTTPError, OSError) as exc:
            return f"{row.session_id[:8]}: {exc}"

    def _do(self, row: Row) -> str | None:
        shown = self.message(row)
        if shown is not None:
            return shown
        sid = row.session_id
        if row.harness == AGY and row.action in (ATTACH, RESUME):
            return self._agy_attach(row)
        if row.action == ATTACH:
            assert row.local is not None and row.local.short is not None
            if row.holder is not None:
                self.tell(
                    f"{row.holder} holds the lease of {sid}. This host has a "
                    "stale copy: what you do here can conflict with it."
                )
                if self.query("attach to the stale copy? [y/N] ").strip() != "y":
                    return "cancelled"
            return self._attach(row, row.local.short)
        if row.action == RESUME:
            return self._resume_and_attach(row, self._lease_workspace(row))
        if row.action == RESTORE:
            return self._restore_and_attach(row, steal=False)
        if row.action == BRING_HERE:
            self.tell(f"{sid} {row.title}")
            self.tell("Restore it on this host, then attach to it.")
            return self._restore_and_attach(row, steal=False)
        assert row.action == REMOTE
        if self.way(row) is not None:
            return self._remote_attach(row)
        return self.teleport_steps(row)

    def _agy_attach(self, row: Row) -> str | None:
        """Attach to the tmux session of an agy session, and settle it when
        the attach ends (see the agy clear spec). Resume the session first if
        no process has it open. The resume does not wait for agy: the user
        sees the pane at once, and can answer a prompt of agy."""
        agy = self.agy
        assert agy is not None
        sid = row.session_id
        name = agy.tmux_name(sid)
        if row.action == ATTACH and row.local is not None and row.local.short:
            # The tmux session of the pane. Before a settle, its name can be
            # that of the conversation before `/clear`.
            name = row.local.short
        if row.action == RESUME:
            collect = _Collect(sid)
            log.addHandler(collect)
            try:
                resumed = agy.resume(sid, None, self._lease_workspace(row), wait=False)
            finally:
                log.removeHandler(collect)
            if not resumed:
                reason = collect.messages[-1] if collect.messages else "not resumed"
                return f"{sid[:8]}: {reason}"
        pid = agy.tmux.sessions().get(name)
        try:
            code = self.run(agy.tmux.attach_argv(name), self.cwd)
        finally:
            settled = agy.finish(pid) if pid is not None else None
        if code != 0:
            return f"tmux attach to {sid[:8]} exited with status {code}"
        if settled is not None and settled.stopped:
            self.tell(
                "The conversation got no message after /clear, so agy is stopped."
            )
        return None

    def way(self, row: Row) -> Way | None:
        """The way to attach to the row's session on its host. None when remote
        attach is off, or when the row has no usable way to its host."""
        if self.no_remote or row.remote is None or row.holder is None:
            return None
        chosen = self.chosen.get(row.holder)
        return chosen if chosen in row.remote.ways else row.remote.ways[0]

    def choose_way(self, row: Row) -> str | None:
        """Let the user select the way to reach the row's host in this run."""
        if self.way(row) is None or row.remote is None or row.holder is None:
            return "no way to reach the host of this session"
        ways = row.remote.ways
        for i, w in enumerate(ways, start=1):
            self.tell(f"  {i}. {w.label()}")
        try:
            answer = self.query(f"way to reach {row.holder} [1-{len(ways)}]: ")
        except (EOFError, KeyboardInterrupt):
            return "cancelled"
        if not answer.strip().isdigit() or not 0 < int(answer) <= len(ways):
            return "cancelled"
        way = ways[int(answer) - 1]
        self.chosen[row.holder] = way
        return f"{row.holder}: via {way.label()}"

    def _remote_attach(self, row: Row) -> str | None:
        way = self.way(row)
        assert way is not None and row.remote is not None and row.holder is not None
        command = argv(
            way, row.remote.client, row.session_id, self.kube_context, row.remote.ssh
        )
        intro = [
            f"{row.session_id} {row.title}",
            f"{row.holder} holds the lease. To attach there, run:",
        ]
        if not self._confirmed(row.holder, row.remote, way, command, intro):
            return "cancelled"
        code = self.run(command, self.cwd)
        return None if code == 0 else self._remote_failure(way, code)

    def _confirmed(
        self, host: str, remote: Remote, way: Way, command: list[str], intro: list[str]
    ) -> bool:
        """The host sent these values. The user confirms them once, and again
        when they change."""
        key = f"remote-attach:{host}"
        pinned = pin(way, remote.client)
        if remote.local or self.ctx.state.get(key) == pinned:
            return True
        for line in intro:
            self.tell(line)
        self.tell(f"    {shlex.join(command)}")
        if self.ctx.state.get(key) is not None:
            self.tell(f"{host} sent a different way or client before.")
        if self.query("run it? [y/N] ").strip() != "y":
            return False
        self.ctx.state.put(key, pinned)
        return True

    @staticmethod
    def _remote_failure(way: Way, code: int) -> str:
        if way.via == "ssh" and code == 255:
            return f"{way.label()}: cannot connect (status 255)"
        return f"{way.label()} exited with status {code}"

    def new(
        self,
        found: Callable[[], Sequence[Row]],
        host: str | None = None,
        workspace: str | None = None,
        harness: str | None = None,
        project: str | None = None,
        project_choices: Sequence[Choice] = (),
    ) -> tuple[str | None, str | None]:
        """Start a new session of `harness` on `host`, in `workspace`, and
        attach to it (see the attach new session spec and the attach new
        harness spec). Ask for the host, the harness and the workspace if they
        are None. Ask for the project if it is None and `project_choices`
        has choices (see "The attach list" in the projects spec). `found` gives
        the rows of the list. Return a message for the list or None, and the
        new session id if it is known."""
        try:
            return self._new(found, host, workspace, harness, project, project_choices)
        except (EOFError, KeyboardInterrupt):
            self.tell("")
            return "cancelled", None
        except (ApiError, httpx.HTTPError, OSError, ValueError) as exc:
            return f"new session: {exc}", None

    def _new(
        self,
        found: Callable[[], Sequence[Row]],
        host: str | None,
        workspace: str | None,
        harness: str | None,
        project: str | None = None,
        project_choices: Sequence[Choice] = (),
    ) -> tuple[str | None, str | None]:
        remotes = {} if self.no_remote else dict(self.remotes())
        if harness is not None:
            self.ctx.state.put(LAST_HARNESS, harness)
        if host is None:
            hosts = self._hosts(remotes, harness)
            if not hosts:
                what = f"{harness} sessions" if harness else "a session"
                return f"no host can start {what}", None
            host = self._choose_host(hosts, remotes)
            if host is None:
                return "cancelled", None
        if host != self.ctx.host and host not in remotes:
            return f"no way to reach {host}", None
        can = self._harnesses_of(host, remotes)
        if harness is None:
            if not can:
                return f"{host} can start no session", None
            harness = self._choose_harness(can)
            if harness is None:
                return "cancelled", None
        elif harness not in can:
            return f"{host} cannot start {harness} sessions", None
        if workspace is None:
            workspace = self._choose_workspace(found(), host)
            if workspace is None:
                return "cancelled", None
        if project is None and project_choices:
            question = Question("project of the new session", project_choices)
            project = self.choose(question)
            if project is None:
                return "cancelled", None
        # A session with no origin has the project `root` by default.
        if project == ROOT:
            project = None
        if host != self.ctx.host:
            return (
                self._new_there(host, remotes[host], workspace, harness, project),
                None,
            )
        if harness == AGY:
            return self._new_agy(workspace, project)
        return self._new_here(workspace, project)

    def _harnesses_of(self, host: str, remotes: Mapping[str, Remote]) -> list[str]:
        """The harnesses that `host` can start, in the sequence of
        `HARNESS_NAMES`. A host record with no value: Claude Code only."""
        if host == self.ctx.host:
            names: Collection[str] = self.harnesses
        else:
            names = remotes[host].harnesses or (CLAUDE_CODE,)
        return [h for h in HARNESS_NAMES if h in names]

    def _hosts(self, remotes: Mapping[str, Remote], harness: str | None) -> list[str]:
        """This host, then the other hosts in name order, that can start
        `harness`, or any harness if it is None."""
        out: list[str] = []
        for h in [self.ctx.host, *sorted(remotes)]:
            can = self._harnesses_of(h, remotes)
            if harness in can if harness is not None else can:
                out.append(h)
        return out

    def _choose_harness(self, can: Sequence[str]) -> str | None:
        """The user's choice of a harness, if the host can start more than
        one. The first row is the last choice. None if the user goes back."""
        if len(can) == 1:
            return can[0]
        last = self.ctx.state.get(LAST_HARNESS)
        rows = sorted(can, key=lambda h: h != last)
        choices = [Choice(h, HARNESS_NAMES[h]) for h in rows]
        picked = self.choose(Question("harness of the new session", choices))
        if picked is not None:
            self.ctx.state.put(LAST_HARNESS, picked)
        return picked

    def _host_way(self, host: str, remote: Remote) -> Way:
        chosen = self.chosen.get(host)
        return chosen if chosen in remote.ways else remote.ways[0]

    def _choose_host(
        self, hosts: Sequence[str], remotes: Mapping[str, Remote]
    ) -> str | None:
        """The host if there is one, else the user's choice. None if the
        user goes back."""
        if len(hosts) == 1:
            return hosts[0]
        choices = [
            Choice(h, "this host")
            if h == self.ctx.host
            else Choice(h, f"via {self._host_way(h, remotes[h]).label()}")
            for h in hosts
        ]
        return self.choose(Question("host of the new session", choices))

    def workspaces(self, found: Sequence[Row], host: str) -> list[str]:
        """The workspaces to offer on `host`: on this host, the current
        directory first; then the workspaces of the leases that `host` holds,
        the session with the latest append first."""
        here = host == self.ctx.host
        out = [self.cwd] if here else []
        held = [
            r.summary["state"]
            for r in found
            if r.summary["state"]["lease"]["state"] == "held"
            and r.summary["state"]["lease"].get("host") == host
        ]
        held.sort(key=lambda s: s.get("last_append") or "", reverse=True)
        for s in held:
            path = s["lease"].get("workspace")
            if not path or path in out or not workspace_ok(path):
                continue
            if here and not os.path.isdir(path):
                continue
            out.append(path)
        return out

    def _choose_workspace(self, found: Sequence[Row], host: str) -> str | None:
        """The user's choice of a workspace on `host`. None if the user goes
        back."""
        here = host == self.ctx.host
        choices = [Choice(p) for p in self.workspaces(found, host)]
        if here:
            choices[0] = Choice(self.cwd, "current directory")

        def typed(text: str) -> str:
            if here:
                path = os.path.expanduser(text)
                if os.path.isabs(path) and os.path.isdir(path):
                    return str(Path(path).resolve())
            else:
                path = text.rstrip("/") or "/"
                if workspace_ok(path):
                    return path
            raise ValueError(f"not an absolute path of a directory on {host}")

        complete = directories if here else None
        return self.choose(Question(f"workspace on {host}", choices, typed, complete))

    def _new_here(
        self, workspace: str, project: str | None
    ) -> tuple[str | None, str | None]:
        self.tell(f"Starting a session in {workspace} on {self.ctx.host}…")
        result = self.launcher.start_idle(workspace)
        if result.session is None or result.job is None:
            job = f" (job {result.job})" if result.job else ""
            return f"not started{job}: {result.reason}", None
        if project is not None:
            # Save the project before the attach. The sync of the first
            # upload can run while the user is attached, and it writes the
            # project. `drop_empty` removes the project with the job.
            projects.save_project(
                self.ctx.state, CLAUDE_CODE, result.session, project, "user", None
            )
        try:
            code = self.run([self.claude, "attach", result.job], workspace)
        except KeyboardInterrupt:
            self.launcher.drop_empty(result.job, result.session)
            raise
        removed = self.launcher.drop_empty(result.job, result.session)
        if code != 0:
            note = "; the job is removed" if removed else ""
            return f"claude attach {result.job} exited with status {code}{note}", None
        if removed:
            self.tell("The new session got no message, so its job is removed.")
            return None, None
        return None, result.session

    def _new_agy(
        self, workspace: str, project: str | None
    ) -> tuple[str | None, str | None]:
        """Start agy in the driver's tmux server, attach to it, and settle
        its tmux session when the attach ends (see the attach new harness
        spec)."""
        agy = self.agy
        if agy is None:
            return "this host cannot run agy sessions (agy or tmux)", None
        self.tell(f"Starting an agy session in {workspace} on {self.ctx.host}…")
        started = agy.start_new(workspace)
        if started.name is None or started.pid is None:
            return f"not started: {started.reason}", None
        if project is not None:
            # agy has no conversation before the first message. The hook of
            # the first conversation, or the settle, gives it the project.
            projects.save_process_project(
                self.ctx.state, AGY, started.pid, process_start(started.pid), project
            )
        try:
            code = self.run(agy.tmux.attach_argv(started.name), workspace)
        except KeyboardInterrupt:
            agy.finish(started.pid)
            raise
        settled = agy.finish(started.pid)
        if code != 0:
            note = "; agy is stopped" if settled.stopped else ""
            return (
                f"tmux attach to {started.name} exited with status {code}{note}",
                None,
            )
        if settled.stopped:
            self.tell("The new session got no message, so agy is stopped.")
        return None, settled.session

    def _new_there(
        self,
        host: str,
        remote: Remote,
        workspace: str,
        harness: str,
        project: str | None = None,
    ) -> str | None:
        way = self._host_way(host, remote)
        # A client that sends no harnesses does not know `--harness`.
        given = harness if remote.harnesses is not None else None
        command = new_argv(
            way, remote.client, workspace, self.kube_context, remote.ssh, given, project
        )
        kind = "an agy session" if harness == AGY else "a session"
        intro = [f"To start {kind} in {workspace} on {host}, run:"]
        if not self._confirmed(host, remote, way, command, intro):
            return "cancelled"
        self.tell(f"Starting {kind} in {workspace} on {host}…")
        code = self.run(command, self.cwd)
        if code == 0:
            return None
        return (
            f"{self._remote_failure(way, code)}; the client on {host} can be "
            "too old for `attach --new`"
        )

    def _attach(self, row: Row, short: str) -> str | None:
        workspace = row.summary["metadata"].get("workspace")
        cwd = workspace if workspace and os.path.isdir(workspace) else self.cwd
        code = self.run([self.claude, "attach", short], cwd)
        if code != 0:
            return f"claude attach {short} exited with status {code}"
        return None

    def _lease_workspace(self, row: Row) -> str | None:
        lease = row.summary["state"]["lease"]
        if lease.get("host") != self.ctx.host:
            return None
        return lease.get("workspace")

    def _resume_and_attach(self, row: Row, home: str | None) -> str | None:
        sid = row.session_id
        collect = _Collect(sid)
        log.addHandler(collect)
        try:
            resumed = self.launcher.resume(sid, None, home)
        finally:
            log.removeHandler(collect)
        if not resumed:
            reason = collect.messages[-1] if collect.messages else "not resumed"
            return f"{sid[:8]}: {reason}"
        run = self._wait_for_job(sid)
        if run is None or run.short is None:
            return f"{sid[:8]}: resumed, but its job is not in the job list"
        return self._attach(row, run.short)

    def _wait_for_job(self, sid: str) -> LocalRun | None:
        """The local run of a session that a resume started: a running job,
        or after `JOB_WAIT`, any job."""
        deadline = self.clock() + JOB_WAIT
        while True:
            continued = self.ctx.state.continued_from(self.adapter.harness)
            run = self.adapter.local_runs(continued).get(sid)
            if run is not None and run.kind == "running":
                return run
            if self.clock() >= deadline:
                return run if run is not None and run.kind == "stopped" else None
            self.sleep(0.5)

    def _workspace(self, row: Row) -> str | None:
        """Ask for the workspace of a restore. None if the user goes back."""
        options = [
            self._lease_workspace(row),
            row.summary["metadata"].get("workspace"),
            self.cwd,
        ]
        default = next(
            (w for w in options if w and os.path.isabs(w) and os.path.isdir(w)),
            self.cwd,
        )
        while True:
            answer = self.query(f"workspace on this host [{default}] (q: back): ")
            answer = answer.strip()
            if answer == "q":
                return None
            path = os.path.expanduser(answer or default)
            if os.path.isabs(path) and os.path.isdir(path):
                return str(Path(path).resolve())
            self.tell(f"{path}: not an absolute path of a directory on this host")

    def _restore_and_attach(self, row: Row, steal: bool) -> str | None:
        workspace = self._workspace(row)
        if workspace is None:
            return "cancelled"
        result = restore(self.ctx, self.adapter, row.session_id, workspace, steal=steal)
        self.tell(f"restored {result.files} files into {result.transcript.parent}")
        return self._resume_and_attach(row, workspace)

    def teleport_steps(self, row: Row) -> str | None:
        """The steps that bring a session of a different host here."""
        if row.action != REMOTE:
            return "the session is not on a different host"
        sid = row.session_id
        if row.harness == AGY:
            return f"{sid[:8]}: agy sessions cannot move to another host"
        state = row.summary["state"]
        lease = state["lease"]
        holder = row.holder or lease.get("host") or "?"
        has = "holds" if lease["state"] == "held" else "has a reservation for"
        live = state.get("liveness")
        self.tell(f"{sid} {row.title}")
        self.tell(f"{holder} {has} the lease.")
        if live is not None:
            self.tell(
                f"liveness: {live['state']} on {live['host']} since {live['since']}"
            )
        self.tell(f"To bring it here, run on {holder}:")
        self.tell(f"    hyperspace teleport {sid} --to {self.ctx.host}")
        if live is not None and live["state"] == "live":
            self.query("press Enter to go back ")
            return None
        self.tell("")
        self.tell(
            f"Or steal the lease, if {holder} is gone. When {holder} appends "
            "again, it learns that it lost the lease and moves its copy aside."
        )
        if live is None or live["state"] == "unknown":
            self.tell(
                f"The liveness is not known: a process can still run on "
                f"{holder}, and the session then becomes conflicted."
            )
        answer = self.query(f"type {holder} to steal the lease, or Enter to go back: ")
        if answer.strip() != holder:
            return None
        return self._restore_and_attach(row, steal=True)


@contextmanager
def _stderr_level(level: int) -> Iterator[None]:
    """Set the level of the log handlers that write to stderr. Curses has
    the screen while the list shows, so log records must not go there."""
    handlers = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h, logging.StreamHandler)
        and getattr(h, "stream", None) is sys.stderr  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    ]
    levels = [h.level for h in handlers]
    for h in handlers:
        h.setLevel(level)
    try:
        yield
    finally:
        for h, old in zip(handlers, levels, strict=True):
            h.setLevel(old)


FOOTER = (
    "↑↓ pgup pgdn move · enter attach · n new · t tail · T teleport · v via"
    " · / filter · s sort · r refresh · q quit"
    " · in a session, ctrl+z comes back here"
)
TREE_FOOTER = (
    "↑↓ move · → ← expand · e all · enter attach · n new · t tail · T teleport"
    " · v via · / filter · s sort · r refresh · q quit"
    " · in a session, ctrl+z comes back here"
)


def _in_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="attach-load", daemon=True).start()


def _session_choice(sid: str, title: str) -> Choice:
    """A session as a choice: its title, else its short id."""
    short = sid[:8]
    return Choice(sid, short, title) if title else Choice(sid, label=short)


@dataclass
class Picker:
    """The list (see "The list" in the attach spec)."""

    load: Callable[[], list[Row]]
    actions: Actions
    cells: Callable[[SessionSummary], Cells]
    tail: Callable[[str], str]
    found: list[Row] = field(default_factory=list[Row])
    selected: str | None = None
    text: str = ""
    status: str = ""
    # Sort by the time of the last message before the status.
    by_time: bool = False
    # The rows of the saved list, to show until the first read ends.
    saved: Callable[[], list[Row]] | None = None
    # Runs a read of the list. The default runs it in a thread, so that the
    # list does not wait for the server or for a subprocess.
    run_load: Callable[[Callable[[], None]], None] = _in_thread
    # The start of the last read.
    loaded_at: float = float("-inf")
    clock: Callable[[], float] = time.monotonic
    # The rows can be older than the last action or `r`, or come from the
    # saved list.
    stale: bool = False
    # The session to select when the rows have it (a new session).
    wanted: str | None = None
    # True while an action has the normal terminal.
    outside: bool = False
    # The curses attribute of each colour name. None until curses starts.
    palette: dict[str, int] | None = None
    # The server has `projects`: the list is the tree of projects, with no
    # groups of hosts.
    tree_mode: bool = False
    # The tree of the last `visible`, and the depth of each shown row.
    tree: projects.Tree | None = None
    depth: dict[str, int] = field(default_factory=dict[str, int])
    expanded: set[str] | None = None
    # The state of the read of the list, which `_lock` protects: a read
    # runs, a read was asked while one ran, and the result of the last read
    # (its rows, or its exception).
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _loading: bool = False
    _again: bool = False
    _result: list[Row] | Exception | None = None

    def run(self) -> int:
        # Curses has a SIGTSTP handler only if the signal has none at the
        # start. Its handler shows the list again after `fg`, also while an
        # action has the terminal.
        previous = signal.signal(signal.SIGTSTP, self.on_suspend)
        try:
            with _stderr_level(logging.CRITICAL + 1):
                return curses.wrapper(self._main)
        finally:
            signal.signal(signal.SIGTSTP, previous)

    def on_suspend(self, signum: int, frame: object) -> None:
        """Ctrl+Z. In an action, cancel the action. In the list, stop this
        process. After `fg`, the main loop draws the list again."""
        if self.outside:
            raise Suspended
        with suppress(curses.error):
            curses.endwin()
        signal.signal(signal.SIGTSTP, signal.SIG_DFL)
        try:
            os.kill(os.getpid(), signal.SIGTSTP)
        finally:
            signal.signal(signal.SIGTSTP, self.on_suspend)

    def visible(self) -> list[Row]:
        """The open rows, then the recently done rows, the newest first."""
        text = self.text.lower()
        found = [r for r in self.found if not text or self._matches(r, text)]
        done = sorted(
            (r for r in found if recently_done(r.summary)),
            key=lambda r: self.cells(r.summary)[1],
        )
        found = [r for r in found if not recently_done(r.summary)]
        if not self.tree_mode:
            return ordered(found, self.cells, self.by_time) + done
        open_rows = self._open_rows()
        by_id = {r.session_id: r for r in open_rows}
        root = next(
            (r for r in open_rows if projects.is_root(r.summary["state"])), None
        )
        self.tree = projects.build(
            [r.summary for r in open_rows],
            root.summary if root is not None else None,
            self._key,
            None if self.by_time else lambda s: self.cells(s)[0],
        )
        if text:
            # A flat list of the rows that match, in the order of the tree.
            matched = {r.session_id for r in found}
            rows = [(0, s) for _, s in self.tree.rows() if s["session_id"] in matched]
        else:
            expanded = self._expanded()
            rows = self.tree.rows(lambda sid: sid in expanded)
        self.depth = {s["session_id"]: d for d, s in rows}
        return [by_id[s["session_id"]] for _, s in rows] + done

    def _open_rows(self) -> list[Row]:
        return [r for r in self.found if not recently_done(r.summary)]

    def _key(self, s: SessionSummary) -> tuple[float, ...]:
        rank, when, _ = self.cells(s)
        return (when, rank) if self.by_time else (rank, when)

    def _expanded(self) -> set[str]:
        """The expanded rows, from the state of the client for this
        host."""
        if self.expanded is None:
            raw = self.actions.ctx.state.get(EXPANDED.format(self.actions.ctx.host))
            try:
                loaded = json.loads(raw) if raw else []
            except ValueError:
                loaded = []
            self.expanded = {x for x in loaded if isinstance(x, str)}
        return self.expanded

    def _set_expanded(self, expanded: set[str]) -> None:
        self.expanded = expanded
        self.actions.ctx.state.put(
            EXPANDED.format(self.actions.ctx.host), json.dumps(sorted(expanded))
        )

    def _toggle(self, current: Row | None, key: int) -> None:
        """→ and `l` expand. ← and `h` collapse, or on a row that is
        collapsed or has no sessions under it, select its project's row."""
        if (
            current is None
            or self.tree is None
            or self.text
            or recently_done(current.summary)
        ):
            return
        sid = current.session_id
        expanded = set(self._expanded())
        has = bool(self.tree.children(sid))
        if key in (curses.KEY_RIGHT, ord("l")):
            if has and sid not in expanded:
                self._set_expanded(expanded | {sid})
        elif has and sid in expanded:
            self._set_expanded(expanded - {sid})
        else:
            parent = self.tree.parent(sid)
            # The sessions under the root session have no indent, but the
            # root row is their project's row.
            shown = projects.shown_under(current.summary)
            root = self.tree.root
            if parent is None and root is not None and shown == root["session_id"]:
                parent = shown
            if parent is not None:
                self.selected = parent

    def _expand_all(self) -> None:
        """`e`: expand all rows, or collapse all rows if all are
        expanded."""
        if self.tree is None:
            return
        projects_ = {sid for sid, rows in self.tree.under.items() if rows}
        if projects_ <= self._expanded():
            self._set_expanded(set())
        else:
            self._set_expanded(self._expanded() | projects_)

    def _matches(self, r: Row, text: str) -> bool:
        """`text` is the start of the session id, or is in the harness, the
        status, the host and workspace, the local state, the title or the
        note. The age changes with time, so the filter does not use it."""
        if r.session_id.startswith(text):
            return True
        _, _, cells = self.cells(r.summary)
        local = r.local_label() if r.group == HERE else ""
        fields = (r.harness, cells[1], cells[2], local, r.title, cells[5])
        return any(text in f.lower() for f in fields)

    def refresh(self, stale: bool = False) -> None:
        """Start a read of the list. If a read runs, start one more when it
        ends, because the running read can be older than the request. With
        `stale`, the rows are older than the request (after an action) until
        that read ends."""
        self.stale = self.stale or stale
        with self._lock:
            if self._loading:
                self._again = True
                return
            self._loading = True
        self.loaded_at = self.clock()
        self.run_load(self._load)
        self._take()

    def _load(self) -> None:
        """Read the list, in the thread of `run_load`."""
        try:
            result: list[Row] | Exception = self.load()
        except Exception as exc:  # noqa: BLE001 - `_take` raises it again
            result = exc
        with self._lock:
            self._result = result
            self._loading = False

    def _take(self) -> None:
        """Show the result of the read that ended, if there is one."""
        with self._lock:
            result, self._result = self._result, None
            again = self._again and not self._loading
            if again:
                self._again = False
        if isinstance(result, ApiError | httpx.HTTPError | OSError):
            self.status = f"cannot read the list: {result}"
        elif isinstance(result, Exception):
            raise result
        elif result is not None:
            self.found = result
            self.stale = self.stale and again
            if self.wanted is not None and any(
                r.session_id == self.wanted for r in result
            ):
                self.selected, self.wanted = self.wanted, None
        if again:
            self.refresh()

    def loading(self) -> bool:
        """True while a read of the list runs."""
        with self._lock:
            return self._loading

    def _refreshing(self) -> bool:
        """True if the status line shows `REFRESHING`: a read runs, and the
        rows are stale or the read is slow."""
        return self.loading() and (
            self.stale or self.clock() - self.loaded_at >= SLOW_LOAD
        )

    def _show_saved(self) -> None:
        """Show the saved list until the first read ends."""
        if self.saved is None or self.found:
            return
        try:
            self.found = self.saved()
        except OSError:
            return
        self.stale = bool(self.found)

    def _main(self, scr: Any) -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        curses.set_escdelay(25)
        if self.palette is None:
            self.palette = _palette()
        self._show_saved()
        self.refresh()
        while True:
            self._take()
            if not self.loading() and self.clock() - self.loaded_at >= REFRESH:
                self.refresh()
            shown = self.visible()
            current = self._current(shown)
            self._draw(scr, shown, current)
            scr.timeout(LOADING_TICK if self.loading() else TICK)
            key = scr.getch()
            if key == -1:
                continue
            if key == 27 and self.text:
                self.text = ""
            elif key in (ord("q"), 27):
                return 0
            elif key in (curses.KEY_UP, ord("k")):
                self._move(shown, current, -1)
            elif key in (curses.KEY_DOWN, ord("j")):
                self._move(shown, current, 1)
            elif key in (curses.KEY_NPAGE, curses.KEY_PPAGE):
                page = max(1, scr.getmaxyx()[0] - 4)
                self._move(shown, current, page if key == curses.KEY_NPAGE else -page)
            elif key in (curses.KEY_HOME, ord("g")):
                self._move(shown, current, -len(shown))
            elif key in (curses.KEY_END, ord("G")):
                self._move(shown, current, len(shown))
            elif key in (10, 13, curses.KEY_ENTER) and current is not None:
                self._enter(scr, current)
            elif key == ord("t") and current is not None:
                self._tail(scr, current)
            elif key == ord("T") and current is not None:
                self._outside_action(
                    scr,
                    current,
                    lambda r: self.actions.do(r, self.actions.teleport_steps),
                )
            elif key == ord("v") and current is not None:
                self._outside_action(scr, current, self.actions.choose_way)
            elif key == ord("n"):
                self._new(scr, current)
            elif self.tree_mode and key in (
                curses.KEY_RIGHT,
                curses.KEY_LEFT,
                ord("l"),
                ord("h"),
            ):
                self._toggle(current, key)
            elif self.tree_mode and key == ord("e"):
                self._expand_all()
            elif key == ord("s"):
                self.by_time = not self.by_time
            elif key == ord("r"):
                self.status = ""
                self.refresh(stale=True)
            elif key == ord("/"):
                self.text = self._read_line(scr, "/")

    def _current(self, shown: list[Row]) -> Row | None:
        for r in shown:
            if r.session_id == self.selected:
                return r
        if shown:
            self.selected = shown[0].session_id
            return shown[0]
        return None

    def _move(self, shown: list[Row], current: Row | None, step: int) -> None:
        if current is None:
            return
        i = min(max(shown.index(current) + step, 0), len(shown) - 1)
        self.selected = shown[i].session_id

    @contextmanager
    def _outside(self, scr: Any) -> Iterator[None]:
        """Give the normal terminal to an action, then take it back."""
        curses.endwin()
        self.outside = True
        with _stderr_level(logging.WARNING):
            try:
                yield
            except Suspended:
                self.status = "cancelled"
            finally:
                self.outside = False
                scr.clear()
                scr.refresh()

    def _enter(self, scr: Any, row: Row) -> None:
        shown = self.actions.message(row)
        if shown is None:
            with self._outside(scr):
                shown = self.actions.do(row)
            self.refresh(stale=True)
        self.status = shown or ""

    def _outside_action(
        self, scr: Any, row: Row, action: Callable[[Row], str | None]
    ) -> None:
        with self._outside(scr):
            try:
                shown = action(row)
            except (EOFError, KeyboardInterrupt):
                shown = "cancelled"
        self.refresh(stale=True)
        self.status = shown or ""

    def _new(self, scr: Any, current: Row | None = None) -> None:
        """Start a new session, attach to it, and then select its row."""
        choices = self._project_choices(current)
        with self._outside(scr):
            shown, sid = self.actions.new(lambda: self.found, project_choices=choices)
        self.wanted = sid
        self.refresh(stale=True)
        self.status = shown or ""

    def _project_choices(self, current: Row | None) -> list[Choice]:
        """The choices of the project of a new session: the selected row (the
        default), its shown project, and `root`."""
        if not self.tree_mode or current is None:
            return []
        out: list[Choice] = []
        state = current.summary["state"]
        if not projects.is_root(state):
            out.append(_session_choice(current.session_id, current.title))
            shown = state.get("shown_under")
            if shown is not None:
                title = shown.get("title") or ""
                out.append(_session_choice(shown["session_id"], title))
        out.append(Choice(ROOT, "the root session"))
        seen: set[str] = set()
        return [c for c in out if not (c.value in seen or seen.add(c.value))]

    def _tail(self, scr: Any, row: Row) -> None:
        """Show the last turns in the normal terminal until the user presses
        Enter. Not a pager: a pager can stop at once for a short text (for
        example `less -F`), and the list then covers the text."""
        with self._outside(scr):
            try:
                self.actions.tell(self.tail(row.session_id))
            except (ApiError, httpx.HTTPError, OSError) as exc:
                self.status = f"cannot read the transcript: {exc}"
                return
            try:
                self.actions.query("press Enter to go back ")
            except (EOFError, KeyboardInterrupt):
                pass

    def _read_line(self, scr: Any, prompt: str) -> str:
        """A line of text at the bottom of the screen. Esc gives no text."""
        height, width = scr.getmaxyx()
        text = ""
        scr.timeout(-1)
        try:
            while True:
                _put(scr, height - 1, 0, (prompt + text)[: width - 1], 0, width)
                scr.clrtoeol()
                try:
                    key = scr.get_wch()
                except curses.error:
                    # A signal, for example after Ctrl+Z and `fg`.
                    continue
                if key in ("\n", "\r", curses.KEY_ENTER):
                    return text
                if key == "\x1b":
                    return ""
                if key in ("\x7f", "\b", curses.KEY_BACKSPACE):
                    text = text[:-1]
                elif isinstance(key, str) and key.isprintable():
                    text += key
        finally:
            scr.timeout(1000)

    def _draw(self, scr: Any, shown: list[Row], current: Row | None) -> None:
        height, width = scr.getmaxyx()
        scr.erase()
        lines: list[tuple[list[tuple[str, int]], int, Row | None]] = []
        heading = None
        # The status column has the same width for all rows, also when the
        # filter hides some of them.
        status_width = min(
            STATUS_WIDTH,
            max(
                (len(_clean(self.cells(r.summary)[2][1])) for r in self.found),
                default=0,
            ),
        )
        # With no open row, the recently done rows follow this line.
        if not shown or not (self.text or self._open_rows()):
            empty = "no open sessions" if not self.text else "no match"
            lines.append(([(empty, 0)], 0, None))
        for r in shown:
            title = self._heading(r)
            if title is not None and title != heading:
                heading = title
                lines.append(([(title, 0)], curses.A_BOLD, None))
            lines.append((self._line(r, status_width, width), 0, r))
        body = max(1, height - 3)
        at = next((i for i, (_, _, r) in enumerate(lines) if r is current), 0)
        top = max(0, at - body + 1)
        head = f"hyperspace attach · {len(self._open_rows())} open sessions"
        head += " · by last message" if self.by_time else " · by status"
        if self.text:
            head += f" · filter: {self.text}"
        _put(scr, 0, 0, head, curses.A_DIM, width)
        for y, (segments, attr, r) in enumerate(lines[top : top + body], start=1):
            if r is not None and r is current:
                attr |= curses.A_REVERSE
            x = 0
            for text, color in segments:
                _put(scr, y, x, text, attr | color, width)
                x += len(text)
        note = self.status
        if self._refreshing():
            note = f"{note} · {REFRESHING}" if note else REFRESHING
        _put(scr, height - 2, 0, note, curses.A_BOLD, width)
        footer = TREE_FOOTER if self.tree_mode else FOOTER
        _put(scr, height - 1, 0, footer, curses.A_DIM, width)
        scr.refresh()

    def _heading(self, r: Row) -> str | None:
        """The heading of the part of the list that has the row, or None for
        the tree of projects."""
        if recently_done(r.summary):
            return RECENT_TITLE
        return None if self.tree_mode else GROUP_TITLES[r.group]

    def _color(self, name: str | None) -> int:
        palette = self.palette if self.palette is not None else {}
        return palette.get(name, 0) if name is not None else 0

    def _line(self, r: Row, status_width: int, width: int) -> list[tuple[str, int]]:
        """The segments of a row, with their colours: the session id, the
        status, the title and the note, then the tags and the age at the right
        edge. The title and the note get the space that remains."""
        _, _, cells = self.cells(r.summary)
        # A local session that has no running job cannot attach at once.
        no_job = r.group == HERE and (r.local is None or r.local.kind == "stopped")
        # The root row shows also when the root session is `done`, in grey.
        status = r.summary["state"].get("status")
        done_root = (
            self.tree_mode
            and projects.is_root(r.summary["state"])
            and status is not None
            and status["status"] == "done"
        )
        grey = self._color("grey")
        label = _clean(cells[1])[:status_width]
        left = [
            ("  ", 0),
            (cells[0][:8], grey if no_job or done_root else 0),
            ("  ", 0),
            (label, self._color(status_color(label))),
            (" " * (status_width - len(label) + 2), 0),
        ]
        right: list[tuple[str, int]] = []
        middle: list[tuple[str, int]] = []
        if self.tree_mode:
            tree_left, summary, path = self._tree_segments(r)
            left += tree_left
            right += summary
            middle += path
        for tag, color in self._tags(r):
            right += [(" ", 0), (f"[{_clean(tag)}]", self._color(color))]
        right.append((f"  {cells[3]:>4}", 0))
        room = width - 1 - sum(len(t) for t, _ in left + right)
        prefix = sum(len(t) for t, _ in middle)
        title = _clean(r.title)[: max(0, room - prefix)]
        middle.append((title, grey if done_root else 0))
        title = "".join(t for t, _ in middle)
        note = _clean(cells[5])
        if note and room - len(title) > 2:
            middle.append((f"  {note}"[: room - len(title)], self._color("grey")))
        used = sum(len(t) for t, _ in middle)
        middle.append((" " * max(0, room - used), 0))
        return left + middle + right

    def _tree_segments(
        self, r: Row
    ) -> tuple[list[tuple[str, int]], list[tuple[str, int]], list[tuple[str, int]]]:
        """The parts of a row of the tree: the indent and the marker
        (before the title), the summary of a collapsed row (at the right),
        and in a filtered list, the titles of the shown projects in grey."""
        tree = self.tree
        if tree is None:
            return [], [], []
        sid = r.session_id
        grey = self._color("grey")
        if self.text:
            path: list[str] = []
            parent = tree.parent(sid)
            seen = {sid}
            while parent is not None and parent not in seen and len(path) < 8:
                seen.add(parent)
                path.append(self._title_of(parent))
                parent = tree.parent(parent)
            text = "".join(f"{_clean(t)[:20]} › " for t in reversed(path))
            return [], [], [(text, grey)] if text else []
        under = tree.descendants(sid)
        indent = "  " * self.depth.get(sid, 0)
        if not under:
            return [(indent + "  ", 0)], [], []
        expanded = sid in self._expanded()
        left = [(indent + ("▾ " if expanded else "▸ "), 0)]
        if expanded:
            return left, [], []
        now_cells = [self.cells(s)[2][1] for s in under]
        counts: dict[str, int] = {}
        for label in now_cells:
            color = status_color(_clean(label))
            if color in ACT_COLORS:
                word = _clean(label).split(",", 1)[0].split(":", 1)[0]
                counts[word] = counts.get(word, 0) + 1
        summary = [(" ", 0), (str(len(under)), 0)]
        for word, n in sorted(counts.items(), key=lambda kv: -kv[1]):
            color = status_color(word)
            summary += [(" · ", 0), (f"{n} {word}", self._color(color))]
        return left, summary, []

    def _title_of(self, sid: str) -> str:
        for r in self.found:
            if r.session_id == sid:
                return r.title or sid[:8]
        return sid[:8]

    def _tags(self, r: Row) -> list[tuple[str, str | None]]:
        """The tags of a row, with their colour names."""
        tags: list[tuple[str, str | None]] = []
        via = r.summary["state"].get("via")
        if (
            self.tree_mode
            and via is not None
            and not self.text
            and not recently_done(r.summary)
        ):
            tags.append((f"via {projects.ref_label(via)[:24]}", "grey"))
        if r.harness != CLAUDE_CODE:
            tags.append((r.harness, None))
        if r.action == CONFLICTED:
            tags.append(("conflicted", "red"))
        if r.action == TERMINAL:
            tags.append(("in terminal", None))
        if r.holder is not None and r.group == HERE:
            tags.append((f"stale: {r.holder}", "red"))
        elif r.holder is not None:
            # Grey: Enter shows the teleport steps, not a remote attach.
            reachable = self.actions.way(r) is not None
            tags.append((r.holder, None if reachable else "grey"))
        return tags


def status_color(label: str) -> str | None:
    """The colour name of a status label of `status_label`, or None."""
    word = label.split(",", 1)[0]
    status, _, rest = word.partition(":")
    reason = rest.partition(":")[0]
    return STATUS_COLORS.get(f"{status}:{reason}", STATUS_COLORS.get(status))


def _palette() -> dict[str, int]:
    """The curses attribute of each colour name. With no colours, only grey
    has an attribute: dim."""
    palette = {"grey": curses.A_DIM}
    try:
        if not curses.has_colors():
            return palette
        curses.start_color()
        try:
            curses.use_default_colors()
            background = -1
        except curses.error:
            background = curses.COLOR_BLACK
        colors = {
            "blue": curses.COLOR_BLUE,
            "yellow": curses.COLOR_YELLOW,
            "green": curses.COLOR_GREEN,
            "red": curses.COLOR_RED,
        }
        if curses.COLORS >= 16:
            # Bright black.
            colors["grey"] = 8
        for pair, (name, color) in enumerate(colors.items(), start=1):
            curses.init_pair(pair, color, background)
            palette[name] = curses.color_pair(pair)
    except curses.error:
        pass
    return palette


def _clean(text: str) -> str:
    """Text from the server on one line, with no escape sequences."""
    return " ".join(printable(text).split("\n")).replace("\t", " ")


def _put(scr: Any, y: int, x: int, text: str, attr: int, width: int) -> None:
    """Write one line of text that fits the screen. Text from the server can
    hold escape sequences and line breaks. Curses raises an error for a write
    to the last cell of the screen, after it writes the text."""
    try:
        scr.addnstr(y, x, _clean(text), max(0, width - x - 1), attr)
    except curses.error:
        pass


def load_rows(
    state: State,
    adapter: JobFiles,
    host: str,
    sessions: Callable[[], list[SessionSummary]],
    remotes: Callable[[], Mapping[str, Remote]] | None = None,
    agy: TmuxDriver | None = None,
) -> list[Row]:
    continued = state.continued_from(adapter.harness)
    others: dict[str, Local] = {}
    if agy is not None:
        runs = {
            sid: LocalRun("running", run.tmux_session, run.pid)
            if run.managed
            else LocalRun("terminal", None, run.pid)
            for sid, run in agy.live().items()
        }
        others[AGY] = (runs, agy.adapter.conversation_ids())
    return rows(
        sessions(),
        adapter.local_runs(continued),
        adapter.transcript_index(),
        host,
        remotes() if remotes is not None else None,
        others,
    )


@dataclass
class Source:
    """The rows of the list: from the server and this host (`load`), or
    from the saved server list and this host (`saved`)."""

    # The state of the main thread, for `saved`.
    state: State
    adapter: JobFiles
    host: str
    # The state key of the saved list (`SAVED_LIST`).
    key: str
    sessions: Callable[[], list[SessionSummary]]
    # `GET /hosts`.
    hosts: Callable[[], list[dict[str, Any]]]
    remotes: Callable[[Sequence[Mapping[str, Any]]], Mapping[str, Remote]]
    agy: TmuxDriver | None = None

    def load(self) -> list[Row]:
        """Read the server first, then this host, so that the local state is
        not older than the server's list. Then save the server's list. This
        can run in a thread, and a connection to the state database works
        only in the thread that opened it."""
        found = self.sessions()
        records = self.hosts()
        with closing(State(self.state.directory)) as own:
            own.put(self.key, json.dumps({"sessions": found, "hosts": records}))
            return self._rows(own, found, records)

    def saved(self) -> list[Row]:
        """The saved server list, with the state of this host now. No rows if
        no list is saved."""
        try:
            body = json.loads(self.state.get(self.key) or "{}")
            found = list(body["sessions"])
            records = list(body["hosts"])
        except (ValueError, KeyError, TypeError):
            return []
        return self._rows(self.state, found, records)

    def _rows(
        self,
        state: State,
        found: list[SessionSummary],
        records: Sequence[Mapping[str, Any]],
    ) -> list[Row]:
        return load_rows(
            state,
            self.adapter,
            self.host,
            lambda: found,
            lambda: self.remotes(records),
            self.agy,
        )
