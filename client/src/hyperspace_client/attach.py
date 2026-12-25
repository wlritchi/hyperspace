"""`hyperspace attach`: a list of the open sessions of the account, and of
the recently done sessions. The user selects a session, and the terminal
connects to it with the command of the session's driver (see the attach
spec, and "Drivers" in the harness plugins spec)."""

from __future__ import annotations

import curses
import json
import logging
import math
import os
import pty
import re
import select
import shlex
import signal
import sqlite3
import subprocess
import sys
import termios
import threading
import time
import tty
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import httpx

from hyperspace_client import drivers, projects, prompt_wire, registry, typeahead
from hyperspace_client.api import ApiError, ProjectConflict, StatusConflict
from hyperspace_client.harness_api import (
    AttachWords,
    Driver,
    Live,
    Trust,
    process_start,
)
from hyperspace_client.prompt import Destinations, Draft, Drafts
from hyperspace_client.reach import Remote, Way, argv, new_argv, pin, workspace_ok
from hyperspace_client.state import State
from hyperspace_client.status import observe, printable, seq, write_outside
from hyperspace_client.sync import Context
from hyperspace_client.teleport import TeleportError, restore
from hyperspace_client.typeahead import Choice, Question, directories
from hyperspace_protocol import (
    CAP_SESSION_STATUS,
    ROOT,
    SNIPPET_END,
    SNIPPET_START,
    ProjectRef,
    SearchMode,
    SearchResponse,
    SessionSummary,
    StatusEvent,
    StatusRequest,
    ValidationError,
)

log = logging.getLogger("hyperspace")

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
# The heading of the results of the search of the server that the filter
# does not show (see "The attach list" in the transcript search spec).
SEARCH_TITLE = "Search"
SEARCHING = "searching…"
# The filter text that the server search needs, in characters.
SEARCH_MIN = 3
# The pause in the typing before each search, in seconds.
TEXT_DELAY = 0.3
HYBRID_DELAY = 1.5
# The wait for a key while the filter is edited, in milliseconds: the
# searches start after pauses in the typing.
EDIT_TICK = 100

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
# The sort key and the cells of a row: session, status, where, age, title,
# note (`status_row` in the CLI).
Cells = tuple[int, float, list[str]]
# The most output that `run_on_terminal` keeps.
_MAX_OUTPUT = 64 * 1024
# The state key of the harness that the user selected last for a new
# session.
LAST_HARNESS = "attach_new_harness"
# The local runs and the sessions with a local copy of a harness (see
# `Driver.local` and `Driver.local_copies`).
Local = tuple[Mapping[str, Live], Collection[str]]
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
# The seconds from `d` to the write of the `done` mark, in which `u` undoes
# the mark with no write (see "Mark done" in the attach done and move spec).
DONE_DELAY = 5.0
# The target of a picked-up session that puts it at the top level, if the
# account has no root session. A session id is a UUID, so it cannot be this
# value.
PICK_TOP = "top level"
# The wait for a key while a mark waits, in milliseconds, so that the
# countdown and the write are on time.
MARK_TICK = 250


def harness_names() -> dict[str, str]:
    """The name for the user of each harness, in the sequence of the
    harness question of `attach --new`."""
    return {h.name: h.display_name for h in registry.harnesses()}


def _words(harness: str) -> AttachWords:
    found = registry.find(harness)
    return found.attach_words if found is not None else AttachWords()


def _noun(harness: str) -> str:
    found = registry.find(harness)
    return found.process_noun if found is not None else harness


def _no_restore(harness: str) -> str:
    """Why the plugin says that the sessions of `harness` cannot move. ""
    if the plugin gives no such text."""
    found = registry.find(harness)
    return found.no_restore if found is not None else ""


@dataclass(frozen=True)
class Row:
    summary: SessionSummary
    group: str
    action: str
    local: Live | None = None
    # The host that holds the lease, or has a reservation for it, if that is
    # a different host.
    holder: str | None = None
    # The ways to attach on the holder (see the remote attach spec).
    remote: Remote | None = None
    # A row of the search results: the first snippet of the search, with
    # the match between `SNIPPET_START` and `SNIPPET_END`.
    snippet: str = ""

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
        words = _words(self.harness)
        if self.action == CONFLICTED:
            label = "conflicted"
        elif self.local is None:
            label = words.no_process if self.action == RESUME else "no local copy"
        elif self.local.kind == "running":
            label = words.running
        elif self.local.kind == "stopped":
            label = words.stopped
        else:
            label = f"in terminal (pid {self.local.pid})"
        if self.holder is not None:
            label += f"; stale: {self.holder} holds the lease"
        return label


def rows(
    sessions: Sequence[SessionSummary],
    local: Mapping[str, Local],
    host: str,
    remotes: Mapping[str, Remote] | None = None,
) -> list[Row]:
    """The row of each session. `local` has the local runs and the local
    copies of each harness that this host can run, and `remotes` the ways
    to reach each other host."""
    out: list[Row] = []
    for s in sessions:
        sid = s["session_id"]
        state = s["state"]
        lease = state["lease"]
        holder = lease.get("host")
        runs, copies = local.get(s["harness"], ({}, ()))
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


def _hosts(r: Row) -> list[str]:
    """The hosts of a row: the host where the session is live, the host
    that holds the lease, and the holder of a stale copy."""
    state = r.summary["state"]
    live = state.get("liveness")
    found = [state["lease"].get("host"), r.holder]
    if live is not None and live["state"] == "live":
        found.append(live["host"])
    return [h for h in found if h]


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
    return sorted(
        found,
        key=lambda r: (
            GROUPS.index(r.group),
            () if by_time else projects.request_order(r.summary),
            *keys[r.session_id],
        ),
    )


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
    """Ctrl+Z before the command has the terminal. It cancels the action, as
    Ctrl+C does (see "Return to the list" in the attach spec)."""


def run_attach(argv: list[str], cwd: str) -> int:
    """Run an attach command in this terminal, in a process group of its
    own. That group gets the terminal, so Ctrl+C goes only to the command.
    After the command sets raw mode, Ctrl+Z ends it (attach spec, A-2).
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
    timeout: float | None,
    env: Mapping[str, str],
    stdin: int | None = None,
    stdout: int | None = None,
    sender: prompt_wire.Sender | None = None,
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

    def resize(*_: object) -> None:
        with suppress(OSError, termios.error):
            termios.tcsetwinsize(fd, termios.tcgetwinsize(tty_out))

    resize()
    saved = termios.tcgetattr(tty_in)
    out = bytearray()
    code: int | None = None
    readable = True
    deadline = time.monotonic() + timeout if timeout is not None else math.inf

    def copy_output() -> None:
        nonlocal readable
        while readable and select.select([fd], [], [], 0)[0]:
            try:
                data = os.read(fd, 4096)
            except OSError:
                data = b""
            if not data:
                readable = False
                return
            os.write(tty_out, data)
            if sender is not None:
                sender.output(fd, data)
            else:
                out.extend(data[: max(0, _MAX_OUTPUT - len(out))])

    tty.setraw(tty_in)
    previous = signal.signal(signal.SIGWINCH, resize) if sender else None
    try:
        while True:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                code = os.waitstatus_to_exitcode(status)
                copy_output()
                break
            if time.monotonic() >= deadline:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                break
            inputs = [tty_in, fd] if readable else [tty_in]
            ready, _, _ = select.select(inputs, [], [], 0.05)
            if tty_in in ready:
                data = os.read(tty_in, 1024)
                if data:
                    try:
                        os.write(fd, data)
                    except OSError:
                        pass
            if fd in ready:
                copy_output()
    finally:
        if previous is not None:
            signal.signal(signal.SIGWINCH, previous)
        termios.tcsetattr(tty_in, termios.TCSADRAIN, saved)
        os.close(fd)
    return code, out.decode(errors="replace")


class _FindSession:
    """While the user is attached to a new process, find its session with
    `find` and give the session the project that the user selected. Thus the
    session gets its project soon after its first message, not only when the
    attach ends. The thread has a state of its own, because a connection to
    the state is for one thread only."""

    def __init__(
        self,
        actions: Actions,
        harness: str,
        project: str,
        find: Callable[[State], str | None],
    ) -> None:
        self._actions = actions
        self._harness = harness
        self._project = project
        self._find = find
        self._done = threading.Event()
        self.session: str | None = None
        self._thread = threading.Thread(
            target=self._work, name="attach-new-project", daemon=True
        )
        self._thread.start()

    def _work(self) -> None:
        actions = self._actions
        try:
            with closing(State(actions.ctx.state.directory)) as own:
                while not self._done.wait(actions.find_interval):
                    sid = self._find(own)
                    if sid is None:
                        continue
                    actions.give_project(self._harness, sid, self._project, own)
                    self.session = sid
                    return
        except Exception:
            # The settle gives the project when the attach ends.
            log.exception("%s: find the new session", self._harness)

    def stop(self) -> str | None:
        """Stop the search. Return the session that got the project, else
        None."""
        self._done.set()
        self._thread.join()
        return self.session


@dataclass
class Actions:
    """The actions of the rows. Each action runs in the normal terminal, not
    in curses, because it can ask questions and the attach command takes the
    terminal."""

    ctx: Context
    # The driver of each harness that this host can run.
    drivers: Mapping[str, Driver]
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
    # The harnesses that `attach --new` can start on this host.
    harnesses: Sequence[str] = (registry.DEFAULT,)
    # The seconds between two calls of `NewStart.find_session`.
    find_interval: float = 2.0
    trust: Callable[[str], Trust | None] = lambda _: None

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
            return _words(row.harness).terminal.format(sid=sid[:8], pid=row.local.pid)
        refused = self._refusal(row)
        if refused is not None:
            return refused
        if row.action == CONFLICTED:
            return (
                f"{sid[:8]} is conflicted: see `hyperspace show {sid}`; "
                "`hyperspace fork` continues one branch under a new id"
            )
        return None

    def _cannot_run(self, harness: str) -> str:
        needs = _words(harness).needs
        why = f" ({needs})" if needs else ""
        return f"this host cannot run {_noun(harness)} sessions{why}"

    def _refusal(self, row: Row) -> str | None:
        """The message of a row of a harness that this host cannot run, or
        whose sessions attach does not restore or move."""
        sid = row.session_id
        if row.action in (ATTACH, RESUME) and row.harness not in self.drivers:
            return f"{sid[:8]}: {self._cannot_run(row.harness)}"
        if _words(row.harness).moves:
            return None
        noun = _noun(row.harness)
        why = _no_restore(row.harness)
        if why and (
            row.action in (RESTORE, BRING_HERE)
            or (row.action == REMOTE and self.way(row) is None)
        ):
            return f"{sid[:8]}: {why}"
        if row.action in (RESTORE, BRING_HERE):
            return (
                f"{sid[:8]}: this host has no copy of the {noun} conversation, "
                f"and Hyperspace cannot restore {noun} sessions"
            )
        if row.action == REMOTE and self.way(row) is None:
            return (
                f"{sid[:8]} runs on {row.holder}; {noun} sessions cannot move to "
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
        if row.action == ATTACH:
            assert row.local is not None
            # A session that cannot move has no lease conflict to resolve
            # here.
            if row.holder is not None and _words(row.harness).moves:
                self.tell(
                    f"{row.holder} holds the lease of {sid}. This host has a "
                    "stale copy: what you do here can conflict with it."
                )
                if self.query("attach to the stale copy? [y/N] ").strip() != "y":
                    return "cancelled"
            return self._attach(row, row.local)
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

    def compose(
        self,
        found: Callable[[], Sequence[Row]],
        host: str | None = None,
        workspace: str | None = None,
        harness: str | None = None,
        project: str | None = None,
        project_choices: Sequence[Choice] = (),
    ) -> tuple[str | None, str | None]:
        """Edit a new message, or resume a local draft."""
        from hyperspace_client.prompt_view import compose

        try:
            remotes = {} if self.no_remote else dict(self.remotes())
            hosts = {
                h: self._harnesses_of(h, remotes) for h in self._hosts(remotes, None)
            }
            homes = {h: r.home for h, r in remotes.items() if r.home}
            homes[self.ctx.host] = str(Path.home())
            host = host or self.ctx.host
            if workspace is None and host == self.ctx.host:
                workspace = self.cwd

            paths: dict[str, list[str]] = {}
            rows: Sequence[Row] | None = None

            def workspaces(name: str) -> list[str]:
                nonlocal rows
                if rows is None:
                    try:
                        rows = found()
                    except (ApiError, httpx.HTTPError) as exc:
                        # The workspace suggestions are optional. Keep the
                        # editor and the path input available.
                        log.warning("workspace suggestions: %s", exc)
                        rows = []
                if name not in paths:
                    paths[name] = self.workspaces(rows, name)
                return paths[name]

            choices = list(project_choices)
            if not any(c.value == ROOT for c in choices):
                choices.append(Choice(ROOT, "the root session"))
            targets = Destinations(
                self.ctx.host,
                self.cwd,
                hosts,
                homes,
                workspaces,
                choices,
                self.ctx.state.get(LAST_HARNESS),
            )
            fresh = Draft(
                host,
                harness or targets.default_harness(host),
                workspace or "",
                project or choices[0].value,
                explicit_harness=harness is not None,
            )
            drafts = Drafts(self.ctx.state, self.ctx.api.cache_identity)
            with _stderr_level(logging.CRITICAL + 1):
                draft = compose(targets, fresh, drafts)
            if draft is None:
                return None, None
            self.ctx.state.put(LAST_HARNESS, draft.harness)
            project = None if draft.project == ROOT else draft.project
            if draft.host != self.ctx.host:
                error = self._new_there(
                    draft.host,
                    remotes[draft.host],
                    draft.workspace,
                    draft.harness,
                    project,
                    draft.model,
                    prompt_wire.Sender(draft.text, lambda: drafts.remove(draft))
                    if draft.text.strip()
                    else None,
                )
                return error, None
            if not draft.text.strip():
                return self._new_here(draft.workspace, draft.harness, project)
            return self.send(draft, lambda: drafts.remove(draft))
        except (EOFError, KeyboardInterrupt):
            return "cancelled", None
        except (ApiError, httpx.HTTPError, OSError, ValueError, sqlite3.Error) as exc:
            return f"new session: {exc}", None

    def send(
        self, draft: Draft, started: Callable[[], None]
    ) -> tuple[str | None, str | None]:
        """Start the first turn with the direct launch checks. The session
        exists before attach, even if the terminal then disconnects."""
        driver = self.drivers.get(draft.harness)
        if driver is None or draft.harness not in self.harnesses:
            return self._cannot_run(draft.harness), None
        item = draft.request()
        words = _words(draft.harness)
        self.tell(
            f"Starting {words.a_session} in {draft.workspace} on {self.ctx.host}…"
        )
        result = drivers.Ticker(driver, trust=self.trust(draft.harness)).launch_direct(
            item
        )
        sid = result.session
        if sid is None:
            return f"not started: {result.reason}", None
        started()
        if draft.project != ROOT:
            self.give_project(draft.harness, sid, draft.project, self.ctx.state)
        live = driver.local(self.ctx.state).get(sid) or Live(
            managed=True, handle=result.job
        )
        return self._connect(driver, sid, live, draft.workspace), sid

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
        return self._new_here(workspace, harness, project)

    def _harnesses_of(self, host: str, remotes: Mapping[str, Remote]) -> list[str]:
        """The harnesses that `host` can start, in the sequence of
        `harness_names`. A host record with no value: the default harness
        only."""
        if host == self.ctx.host:
            names: Collection[str] = self.harnesses
        else:
            names = remotes[host].harnesses or (registry.DEFAULT,)
        return [h for h in harness_names() if h in names]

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
        names = harness_names()
        choices = [Choice(h, names[h]) for h in rows]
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
        self, workspace: str, harness: str, project: str | None
    ) -> tuple[str | None, str | None]:
        """Start a new session with no first message, attach to it, and
        settle it when the attach ends (see the attach new session spec and
        the attach new harness spec)."""
        driver = self.drivers.get(harness)
        if driver is None:
            return self._cannot_run(harness), None
        words = _words(harness)
        self.tell(f"Starting {words.a_session} in {workspace} on {self.ctx.host}…")
        started = driver.start_new(workspace)
        if started.live is None:
            job = f" (job {started.handle})" if started.handle else ""
            return f"not started{job}: {started.reason}", None
        if project is not None:
            # Save the project before the attach. The sync of the first
            # upload can run while the user is attached, and it writes the
            # project. The settle removes the project with the session. A
            # harness that makes no session before the first message gets the
            # project of the process: the hook of the first session, or the
            # settle, gives it to the session. With no process either, the
            # project goes to the session that `find_session` finds during
            # the attach, else to the session of the settle.
            if started.session is not None:
                projects.save_project(
                    self.ctx.state, harness, started.session, project, "user", None
                )
            elif started.pid is not None:
                projects.save_process_project(
                    self.ctx.state,
                    harness,
                    started.pid,
                    process_start(started.pid),
                    project,
                )
        watch: _FindSession | None = None
        find = started.find_session
        if project is not None and started.session is None and started.pid is None:
            watch = _FindSession(self, harness, project, find) if find else None
        command = driver.attach_argv(None, started.live)
        # The log records of the search must not go over the screen of the
        # harness. The log file gets them.
        quiet = nullcontext() if watch is None else _stderr_level(logging.CRITICAL + 1)
        try:
            with quiet:
                code = self.run(command.argv, workspace)
        except KeyboardInterrupt:
            if watch is not None:
                watch.stop()
            driver.settle(started.live, started.session, True)
            raise
        given = watch.stop() if watch is not None else None
        settled = driver.settle(started.live, started.session, True)
        if (
            project is not None
            and started.session is None
            and started.pid is None
            and given is None
            and settled.session is not None
        ):
            self.give_project(harness, settled.session, project, self.ctx.state)
        if code != 0:
            note = f"; {words.ended_note}" if settled.stopped else ""
            return f"{command.label} exited with status {code}{note}", None
        if settled.stopped:
            self.tell(f"The new session got no message, so {words.ended}.")
            return None, None
        return None, settled.session

    def give_project(self, harness: str, sid: str, project: str, state: State) -> None:
        """Give the new session `sid` the project that the user selected.
        The sync of its first message can be done already, so send the
        project now. `state` is the state of this thread."""
        projects.save_project(state, harness, sid, project, "user", None)
        try:
            projects.send_project(self.ctx.api, state, harness, sid)
        except (ApiError, httpx.HTTPError) as exc:
            log.warning("%s: project: %s", sid, exc)

    def _new_there(
        self,
        host: str,
        remote: Remote,
        workspace: str,
        harness: str,
        project: str | None = None,
        model: str = "",
        sender: prompt_wire.Sender | None = None,
    ) -> str | None:
        way = self._host_way(host, remote)
        # A client that sends no harnesses does not know `--harness`.
        given = harness if remote.harnesses is not None or sender else None
        command = new_argv(
            way,
            remote.client,
            workspace,
            self.kube_context,
            remote.ssh,
            given,
            project,
            model,
            sender is not None,
        )
        kind = _words(harness).a_session
        intro = [f"To start {kind} in {workspace} on {host}, run:"]
        if not self._confirmed(host, remote, way, command, intro):
            return "cancelled"
        self.tell(f"Starting {kind} in {workspace} on {host}…")
        if sender is None:
            code = self.run(command, self.cwd)
        else:
            code, _ = run_on_terminal(
                command, self.cwd, None, os.environ, sender=sender
            )
            if not sender.accepted or code is None:
                return (
                    f"No launch confirmation from {host} (status {code}). Draft kept. "
                    "Check the session list before retrying. Both clients need prompt support."
                )
            if code:
                return f"Session started on {host}. {self._remote_failure(way, code)}"
        if code == 0:
            return None
        return (
            f"{self._remote_failure(way, code)}; the client on {host} can be "
            "too old for `attach --new`"
        )

    def _attach(self, row: Row, live: Live) -> str | None:
        """Connect this terminal to the process `live` of the row's session,
        and settle the process when the attach ends."""
        driver = self.drivers[row.harness]
        return self._connect(
            driver, row.session_id, live, row.summary["metadata"].get("workspace")
        )

    def _connect(
        self, driver: Driver, sid: str, live: Live, workspace: str | None
    ) -> str | None:
        command = driver.attach_argv(sid, live)
        cwd = self.cwd
        if command.in_workspace and workspace and os.path.isdir(workspace):
            cwd = workspace
        try:
            code = self.run(command.argv, cwd)
        finally:
            settled = driver.settle(live, sid)
        if code != 0:
            return f"{command.label} exited with status {code}"
        if settled.stopped:
            ended = _words(driver.harness).ended
            self.tell(f"The conversation got no message after /clear, so {ended}.")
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
            resumed = self.drivers[row.harness].resume_attach(sid, home)
        finally:
            log.removeHandler(collect)
        if resumed is None:
            reason = collect.messages[-1] if collect.messages else "not resumed"
            return f"{sid[:8]}: {reason}"
        if isinstance(resumed, str):
            return f"{sid[:8]}: {resumed}"
        return self._attach(row, resumed)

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
        driver = self.drivers[row.harness]
        restorer = driver.restorer
        if restorer is None:
            noun = _noun(row.harness)
            return f"{row.session_id[:8]}: Hyperspace cannot restore {noun} sessions"
        result = restore(
            driver.context(), restorer, row.session_id, workspace, steal=steal
        )
        self.tell(f"restored {result.files} files into {result.transcript.parent}")
        return self._resume_and_attach(row, workspace)

    def mark_done(self, row: Row) -> StatusEvent | str:
        """Write an explicit `done` from the user for the row's session, as
        `hyperspace done --by-user` does, but with no close (see "Mark done"
        in the attach done and move spec). Return the event, or a message for
        the list."""
        short = row.session_id[:8]
        request: dict[str, Any] = {
            "status": "done",
            "source_kind": "user",
            "explicit": True,
        }
        try:
            if not self.ctx.api.has_capability(CAP_SESSION_STATUS):
                return "the server has no session status"
            event = write_outside(self.ctx, row.harness, row.session_id, request)
        except (ApiError, httpx.HTTPError, OSError) as exc:
            return f"{short}: not marked done: {exc}"
        if event is None:
            return f"{short}: not marked done: the status changed during the write"
        return event

    def reopen(self, row: Row, done: StatusEvent) -> StatusEvent | str:
        """Undo the `done` mark `done`: write `ready`, reason `idle`, from the
        user, as `hyperspace reopen --by-user` does. The base is the mark, so
        that the write does not replace a status that came after it. Return
        the event, or a message for the list."""
        short = row.session_id[:8]
        request = cast(
            StatusRequest,
            {
                "status": "ready",
                "reason": "idle",
                "source_kind": "user",
                "explicit": True,
                "base_seq": seq(done),
            },
        )
        try:
            event = self.ctx.api.add_status(row.harness, row.session_id, request)
        except StatusConflict:
            return f"{short}: not reopened: the status changed after the mark"
        except (ApiError, httpx.HTTPError, OSError) as exc:
            return f"{short}: not reopened: {exc}"
        local = self.ctx.state.session(row.harness, row.session_id)
        if local.transcript:
            observe(self.ctx.state, local, event, self.ctx.host)
        return event

    def move(self, row: Row, project: str) -> str | None:
        """Write `project` (a session id or `root`) as the project of the
        row's session, from the user, as `hyperspace project --by-user`
        does. Return None, or a message for the list."""
        short = row.session_id[:8]
        try:
            projects.move(self.ctx.api, row.harness, row.session_id, project, "user")
        except ProjectConflict:
            return f"{short}: not moved: another writer moved it first"
        except ApiError as exc:
            if exc.code == "not_found":
                why = "the project is not a session that this host can read"
            elif exc.code in ("cycle", "root"):
                why = exc.detail or exc.code
            else:
                why = str(exc)
            return f"{short}: not moved: {why}"
        except (httpx.HTTPError, OSError, ValidationError) as exc:
            return f"{short}: not moved: {exc}"
        return None

    def teleport_steps(self, row: Row) -> str | None:
        """The steps that bring a session of a different host here."""
        if row.action != REMOTE:
            return "the session is not on a different host"
        sid = row.session_id
        if not _words(row.harness).moves:
            why = _no_restore(row.harness)
            if why:
                return f"{sid[:8]}: {why}"
            noun = _noun(row.harness)
            return f"{sid[:8]}: {noun} sessions cannot move to another host"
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
    "↑↓ pgup pgdn move · enter attach · n new · d done · u undo · t tail"
    " · T teleport · v via · / filter · s sort · r refresh · q quit"
    " · in a session, ctrl+z comes back here"
)
EDIT_FOOTER = "type to filter · ↑↓ move · enter done · esc clear"
TREE_FOOTER = (
    "↑↓ move · → ← expand · e all · enter attach · n new · d done · m move"
    " · u undo · t tail · T teleport · v via · / filter · s sort · r refresh"
    " · q quit · in a session, ctrl+z comes back here"
)
PICK_FOOTER = "↑↓ choose project · → ← expand · enter put here · esc cancel"


@dataclass
class _Mark:
    """A `done` mark or a move of this run of the list, for `u`."""

    row: Row
    # A mark: the time of its write while it waits, and its event after
    # the write.
    due: float | None = None
    event: StatusEvent | None = None
    # A move: the stored project before the move.
    before: str | None = None

    @property
    def waits(self) -> bool:
        return self.due is not None and self.event is None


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
    # The search of the server (`Api.search`). None: the server has none.
    search: Callable[[str, SearchMode], SearchResponse] | None = None
    # The rows of sessions that the list did not read (`Source.rows_of`).
    rows_of: Callable[[list[SessionSummary]], list[Row]] | None = None
    # The filter text is being edited, and the time of its last change.
    editing: bool = False
    typed_at: float = float("-inf")
    # The search results for the filter text: the text, the mode, and the
    # rows (a row has the first snippet).
    results: tuple[str, SearchMode, list[Row]] | None = None
    # The session ids of the rows that `visible` added from the results.
    search_ids: set[str] = field(default_factory=set[str])
    # The last search that started, so that a failed search does not run
    # again for the same text.
    _asked: tuple[str, SearchMode] | None = None
    # The state of the search of the server, which `_lock` protects: a
    # search runs, and the result of the last one.
    _searching: bool = False
    _search_result: tuple[str, SearchMode, SearchResponse | Exception] | None = None
    # The state of the read of the list, which `_lock` protects: a read
    # runs, a read was asked while one ran, and the result of the last read
    # (its rows, or its exception).
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _loading: bool = False
    _again: bool = False
    _result: list[Row] | Exception | None = None
    # The `done` marks and the moves of this run, the newest last (see the
    # attach done and move spec).
    marks: list[_Mark] = field(default_factory=list[_Mark])
    # The session that `m` picked up. While it is set, `selected` is the
    # target: a session id, or `PICK_TOP`.
    picked: str | None = None

    def run(self) -> int:
        # Curses has a SIGTSTP handler only if the signal has none at the
        # start. Its handler shows the list again after `fg`, also while an
        # action has the terminal.
        previous = signal.signal(signal.SIGTSTP, self.on_suspend)
        failed: list[str] = []
        try:
            with _stderr_level(logging.CRITICAL + 1):
                code = curses.wrapper(self._main)
        finally:
            signal.signal(signal.SIGTSTP, previous)
            # The end of the command writes the marks that wait. The list is
            # closed, so the errors go to stderr.
            _, failed = self._write_marks(due_only=False)
            for message in failed:
                print(printable(message), file=sys.stderr)
        return 1 if failed else code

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
        """The rows that the filter shows, then the search results that are
        not among them."""
        shown = self._filtered()
        self.search_ids = set()
        text = self.text.strip()
        if not text or self.results is None or self.results[0] != text:
            return shown
        ids = {r.session_id for r in shown}
        loaded = {r.session_id: r for r in self.found}
        for row in self.results[2]:
            if row.session_id in ids:
                continue
            ids.add(row.session_id)
            self.search_ids.add(row.session_id)
            base = loaded.get(row.session_id, row)
            shown.append(replace(base, snippet=row.snippet))
        return shown

    def _filtered(self) -> list[Row]:
        """The open rows, then the recently done rows, the newest first."""
        text = self.text.lower()
        # The rank of each row that matches the filter. With no filter, all
        # rows have the same rank.
        tiers: dict[str, int] = {}
        for r in self.found:
            tier = self._tier(r, text) if text else 0
            if tier is not None:
                tiers[r.session_id] = tier
        found = [r for r in self.found if r.session_id in tiers]
        done = sorted(
            (r for r in found if recently_done(r.summary)),
            key=lambda r: (tiers[r.session_id], self.cells(r.summary)[1]),
        )
        found = [r for r in found if not recently_done(r.summary)]
        if not self.tree_mode:
            # The groups stay in their sequence, because each group has a
            # heading. The sort is stable: in a rank, the rows keep the
            # sequence of `ordered`.
            return (
                sorted(
                    ordered(found, self.cells, self.by_time),
                    key=lambda r: (GROUPS.index(r.group), tiers[r.session_id]),
                )
                + done
            )
        open_rows = self._open_rows()
        by_id = {r.session_id: r for r in open_rows}
        root = next(
            (r for r in open_rows if projects.is_root(r.summary["state"])), None
        )
        self.tree = projects.build(
            [r.summary for r in open_rows],
            root.summary if root is not None else None,
            self._key,
            None if self.by_time else self._rank,
        )
        if self.picked is not None:
            placed = self._picking_rows(self.tree, open_rows)
            if placed is not None:
                self.depth = {s["session_id"]: d for d, s in placed}
                return [by_id[s["session_id"]] for _, s in placed]
            self.status = f"{self.picked[:8]} is not an open session now; not moved"
            self.selected, self.picked = self.picked, None
        if text:
            # A flat list of the rows that match, in the order of the tree.
            # A row with a better rank comes first.
            rows = sorted(
                ((0, s) for _, s in self.tree.rows() if s["session_id"] in tiers),
                key=lambda row: tiers[row[1]["session_id"]],
            )
        else:
            expanded = self._expanded()
            rows = self.tree.rows(lambda sid: sid in expanded)
        self.depth = {s["session_id"]: d for d, s in rows}
        return [by_id[s["session_id"]] for _, s in rows] + done

    def _open_rows(self) -> list[Row]:
        return [r for r in self.found if not recently_done(r.summary)]

    def _rank(self, s: SessionSummary) -> int:
        return self.cells(s)[0]

    def _picking_rows(
        self, tree: projects.Tree, open_rows: list[Row]
    ) -> list[tuple[int, SessionSummary]] | None:
        """The rows of the tree while a session is picked up (see "Move" in
        the attach done and move spec). The other rows keep the order of
        `tree`, and the picked-up session is under the target, collapsed.
        None if the picked-up session is not an open row."""
        picked = self.picked
        moving = next((r.summary for r in open_rows if r.session_id == picked), None)
        if picked is None or moving is None:
            return None
        expanded = self._expanded() - {picked}
        out = [
            (d, s)
            for d, s in tree.rows(lambda sid: sid in expanded)
            if s["session_id"] != picked
        ]
        ids = [s["session_id"] for _, s in out]
        root = tree.root["session_id"] if tree.root is not None else None
        target = self.selected
        under = None if target in (PICK_TOP, root) else target
        if under is not None and under not in ids:
            # The target is not in the list now. `_current` selects a
            # different one.
            return out
        # A tree with the session under the target gives its place among
        # the sessions under the target.
        state = {**moving["state"]}
        state.pop("via", None)
        others = [r.summary for r in open_rows if r.session_id != picked]
        state["shown_under"] = next(
            (_ref(s) for s in others if s["session_id"] == under), None
        )
        moved = cast(SessionSummary, {**moving, "state": state})
        rank = None if self.by_time else self._rank
        placed = projects.build([*others, moved], tree.root, self._key, rank)
        level = placed.children(under) if under is not None else placed.top
        after = [s["session_id"] for s in level]
        after = after[after.index(picked) + 1 :] if picked in after else []
        if under is not None and under not in expanded:
            at = ids.index(under) + 1
            depth = out[at - 1][0] + 1
        else:
            following = next((sid for sid in after if sid in ids), None)
            if following is not None:
                at = ids.index(following)
                depth = out[at][0]
            elif under is None:
                at, depth = len(out), 0
            else:
                at = ids.index(under) + 1
                depth = out[at - 1][0] + 1
                while at < len(out) and out[at][0] >= depth:
                    at += 1
        out.insert(at, (depth, moving))
        return out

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

    def _tier(self, r: Row, text: str) -> int | None:
        """The rank of the row for the filter `text`, or None if the row
        does not match. 0: `text` is in a host of the row. 1: `text` is in
        the title. 2: `text` is the start of the session id, or is in the
        harness, the status, the workspace, the local state or the note. The
        age changes with time, so the filter does not use it."""
        if any(text in h.lower() for h in _hosts(r)):
            return 0
        if text in r.title.lower():
            return 1
        if r.session_id.startswith(text):
            return 2
        _, _, cells = self.cells(r.summary)
        local = r.local_label() if r.group == HERE else ""
        fields = (r.harness, cells[1], cells[2], local, cells[5])
        return 2 if any(text in f.lower() for f in fields) else None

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
            self._search_tick()
            wrote, failed = self._write_marks(due_only=True)
            if failed:
                self.status = failed[-1]
            if wrote:
                self.refresh(stale=True)
            shown = self.visible()
            current = self._current(shown)
            self._draw(scr, shown, current)
            if self.editing:
                scr.timeout(EDIT_TICK)
                try:
                    wide = scr.get_wch()
                except curses.error:
                    # No key, or a signal (for example after Ctrl+Z and `fg`).
                    continue
                self._edit(wide, shown, current)
                continue
            busy = self.loading() or self._search_busy()
            tick = LOADING_TICK if busy else TICK
            if any(m.waits for m in self.marks):
                tick = min(tick, MARK_TICK)
            scr.timeout(tick)
            key = scr.getch()
            if key == -1:
                continue
            if self.picked is not None:
                self._pick_key(scr, key, shown, current)
            elif key == 27 and self.text:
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
            elif key == ord("d"):
                self._mark(current)
            elif key == ord("u"):
                self._undo()
            elif key == ord("m"):
                self._pick(current)
            elif key == ord("s"):
                self.by_time = not self.by_time
            elif key == ord("r"):
                self.status = ""
                self.refresh(stale=True)
            elif key == ord("/"):
                self.editing = True
                self.typed_at = self.clock()

    def _edit(self, key: int | str, shown: list[Row], current: Row | None) -> None:
        """A key while the filter text is edited."""
        if key in ("\n", "\r", curses.KEY_ENTER):
            self.editing = False
        elif key == "\x1b":
            self.editing = False
            self.text = ""
        elif key in ("\x7f", "\b", curses.KEY_BACKSPACE):
            self.text = self.text[:-1]
            self.typed_at = self.clock()
        elif key == curses.KEY_UP:
            self._move(shown, current, -1)
        elif key == curses.KEY_DOWN:
            self._move(shown, current, 1)
        elif isinstance(key, str) and key.isprintable():
            self.text += key
            self.typed_at = self.clock()

    # --- The search of the server --------------------------------------------

    def _search_busy(self) -> bool:
        """True while a search runs or waits for a pause in the typing."""
        with self._lock:
            if self._searching:
                return True
        text = self.text.strip()
        if self.search is None or len(text) < SEARCH_MIN:
            return False
        return self.results is None or self.results[:2] != (text, "hybrid")

    def _search_tick(self) -> None:
        """Take the result of the last search, and start the search that the
        filter text wants: `text` after a short pause in the typing, then
        `hybrid` after a longer one."""
        self._take_search()
        text = self.text.strip()
        search = self.search
        if search is None or len(text) < SEARCH_MIN:
            return
        done = self.results[1] if self.results and self.results[0] == text else None
        idle = self.clock() - self.typed_at
        mode: SearchMode
        if done != "hybrid" and idle >= HYBRID_DELAY:
            mode = "hybrid"
        elif done is None and idle >= TEXT_DELAY:
            mode = "text"
        else:
            return
        if self._asked == (text, mode):
            return
        with self._lock:
            if self._searching:
                return
            self._searching = True
        self._asked = (text, mode)

        def work() -> None:
            try:
                result: SearchResponse | Exception = search(text, mode)
            except Exception as exc:  # noqa: BLE001 - `_take_search` shows it
                result = exc
            with self._lock:
                self._search_result = (text, mode, result)
                self._searching = False

        self.run_load(work)
        self._take_search()

    def _take_search(self) -> None:
        with self._lock:
            found = self._search_result
            self._search_result = None
        if found is None:
            return
        text, mode, result = found
        if isinstance(result, Exception):
            log.info("search: %s", result)
            self.status = "the search failed"
            return
        if text != self.text.strip():
            return
        loaded = {r.session_id: r for r in self.found}
        missing = [
            r["session"]
            for r in result["results"]
            if r["session"]["session_id"] not in loaded
        ]
        made = (
            {r.session_id: r for r in self.rows_of(missing)}
            if missing and self.rows_of is not None
            else {}
        )
        out: list[Row] = []
        for r in result["results"]:
            sid = r["session"]["session_id"]
            row = loaded.get(sid) or made.get(sid)
            if row is None:
                continue
            first = r["snippets"][0]["text"] if r["snippets"] else ""
            out.append(replace(row, snippet=first))
        self.results = (text, mode, out)

    # --- Marks and moves (see the attach done and move spec) -----------------

    def _mark(self, current: Row | None) -> None:
        """`d`: mark the row's session `done` after `DONE_DELAY`."""
        if current is None:
            return
        sid = current.session_id
        status = current.summary["state"].get("status")
        if status is not None and status["status"] == "done":
            self.status = f"{sid[:8]} is done already"
        elif any(m.waits and m.row.session_id == sid for m in self.marks):
            self.status = f"{sid[:8]} is marked already · u undo"
        else:
            self.marks.append(_Mark(current, due=self.clock() + DONE_DELAY))
            self.status = ""

    def _write_marks(self, due_only: bool) -> tuple[bool, list[str]]:
        """Write the marks that wait: with `due_only`, only those whose time
        came. Return whether a mark was written, and the errors."""
        now = self.clock()
        wrote = False
        failed: list[str] = []
        for m in list(self.marks):
            if not m.waits or (due_only and m.due is not None and m.due > now):
                continue
            result = self.actions.mark_done(m.row)
            if isinstance(result, str):
                self.marks.remove(m)
                failed.append(result)
                continue
            m.event = result
            wrote = True
            self._update(m.row.session_id, {"status": result})
        return wrote, failed

    def _leave(self) -> bool:
        """Write the marks that wait, before an action that leaves the list.
        False if a write failed: the list then shows the error, and does not
        do the action."""
        wrote, failed = self._write_marks(due_only=False)
        if wrote:
            self.refresh(stale=True)
        if failed:
            self.status = failed[-1]
        return not failed

    def _update(
        self, sid: str, changes: Mapping[str, object], drop: Collection[str] = ()
    ) -> None:
        """Change the state of a session's row after a write, until a read of
        the list gives the new state."""
        out: list[Row] = []
        for r in self.found:
            if r.session_id == sid:
                state = {k: v for k, v in r.summary["state"].items() if k not in drop}
                state.update(changes)
                summary = cast(SessionSummary, {**r.summary, "state": state})
                r = replace(r, summary=summary)
            out.append(r)
        self.found = out

    def _undo(self) -> None:
        """`u`: undo the last mark or move of this run."""
        if not self.marks:
            self.status = "nothing to undo"
            return
        m = self.marks.pop()
        sid = m.row.session_id
        if m.before is not None:
            failed = self.actions.move(m.row, m.before)
            if failed is not None:
                self.status = failed
                return
            old = m.row.summary["state"]
            changes: dict[str, object] = {"shown_under": old.get("shown_under")}
            if "project" in old:
                changes["project"] = old["project"]
            if "via" in old:
                changes["via"] = old["via"]
            self._update(sid, changes, drop=("via",))
            where = projects.ref_label(old.get("shown_under"))
            self.status = f"{sid[:8]} is back under {_clean(where)}"
        elif m.event is None:
            self.status = f"{sid[:8]} stays open: the mark is undone"
        else:
            result = self.actions.reopen(m.row, m.event)
            if isinstance(result, str):
                self.status = result
                return
            self._update(sid, {"status": result})
            self.status = f"{sid[:8]} is open again"
        self.selected = sid
        self.refresh(stale=True)

    def _pick(self, current: Row | None) -> None:
        """`m`: pick up the row's session. The cursor goes to the row of its
        project, which is the first target."""
        if current is None:
            return
        sid = current.session_id
        if not self.tree_mode:
            self.status = "moves need a server with projects"
            return
        if projects.is_root(current.summary["state"]):
            self.status = "the root session has no project, so it cannot move"
            return
        if recently_done(current.summary):
            self.status = f"{sid[:8]} is done, so it is not in the tree"
            return
        if all(r.session_id != sid for r in self._open_rows()):
            self.status = f"{sid[:8]} is not in the tree"
            return
        if any(m.waits and m.row.session_id == sid for m in self.marks):
            self.status = f"{sid[:8]} is marked done · u undo, then move it"
            return
        self.text = ""
        self.editing = False
        self._filtered()
        tree = self.tree
        assert tree is not None
        parent = tree.parent(sid)
        # The rows above the target must be expanded, so that it shows.
        above: list[str] = []
        up = tree.parent(parent) if parent is not None else None
        while up is not None and up not in above:
            above.append(up)
            up = tree.parent(up)
        if not set(above) <= self._expanded():
            self._set_expanded(self._expanded() | set(above))
        if parent is None:
            parent = tree.root["session_id"] if tree.root is not None else PICK_TOP
        self.picked = sid
        self.selected = parent
        self.status = ""

    def _targets(self, shown: list[Row]) -> list[str]:
        """The targets of the picked-up session, in the sequence of the
        list."""
        top = [PICK_TOP] if self.tree is not None and self.tree.root is None else []
        return top + [r.session_id for r in shown if r.session_id != self.picked]

    def _pick_key(
        self, scr: Any, key: int, shown: list[Row], current: Row | None
    ) -> None:
        """A key while a session is picked up."""
        picked = self.picked
        assert picked is not None
        targets = self._targets(shown)
        at = targets.index(self.selected) if self.selected in targets else 0
        page = max(1, scr.getmaxyx()[0] - 4)
        steps = {
            curses.KEY_UP: -1,
            ord("k"): -1,
            curses.KEY_DOWN: 1,
            ord("j"): 1,
            curses.KEY_PPAGE: -page,
            curses.KEY_NPAGE: page,
            curses.KEY_HOME: -len(targets),
            ord("g"): -len(targets),
            curses.KEY_END: len(targets),
            ord("G"): len(targets),
        }
        if key in (27, ord("q")):
            self.status = f"{picked[:8]}: not moved"
            self.selected, self.picked = picked, None
        elif key in steps and targets:
            self.selected = targets[min(max(at + steps[key], 0), len(targets) - 1)]
        elif key in (curses.KEY_RIGHT, curses.KEY_LEFT, ord("l"), ord("h")):
            self._toggle(current, key)
        elif key in (10, 13, curses.KEY_ENTER):
            self._place(current)

    def _target_label(self, current: Row | None) -> str:
        """The target of the picked-up session, for the user."""
        if current is None:
            return "the top level"
        root = self.tree.root if self.tree is not None else None
        if root is not None and current.session_id == root["session_id"]:
            return "the root session"
        return _clean(current.title) or current.session_id[:8]

    def _place(self, current: Row | None) -> None:
        """Enter while a session is picked up: move it under the target."""
        picked = self.picked
        self.picked = None
        row = next((r for r in self.found if r.session_id == picked), None)
        if picked is None or row is None:
            return
        self.selected = picked
        tree = self.tree
        root = tree.root if tree is not None else None
        label = self._target_label(current)
        under: SessionSummary | None
        if current is None or (
            root is not None and current.session_id == root["session_id"]
        ):
            project, under = ROOT, root
        else:
            project, under = current.session_id, current.summary
        info = row.summary["state"].get("project")
        before = info["project"] if info is not None else ROOT
        if project == before:
            self.status = f"{picked[:8]}: not moved: it is under {label} already"
            return
        failed = self.actions.move(row, project)
        if failed is not None:
            self.status = failed
            return
        self.marks.append(_Mark(row, before=before))
        changes: dict[str, object] = {
            "project": {
                "project": project,
                "rule": "event",
                "seq": (info["seq"] if info is not None else 0) + 1,
            },
            "shown_under": _ref(under) if under is not None else None,
        }
        self._update(picked, changes, drop=("via",))
        if under is not None and under is not root:
            self._set_expanded(self._expanded() | {under["session_id"]})
        self.status = f"{picked[:8]} moved under {label} · u undo"
        self.refresh(stale=True)

    def _current(self, shown: list[Row]) -> Row | None:
        if self.picked is not None:
            targets = self._targets(shown)
            if self.selected not in targets:
                self.selected = targets[0] if targets else PICK_TOP
            return next((r for r in shown if r.session_id == self.selected), None)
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
            if not self._leave():
                return
            with self._outside(scr):
                shown = self.actions.do(row)
            self.refresh(stale=True)
        self.status = shown or ""

    def _outside_action(
        self, scr: Any, row: Row, action: Callable[[Row], str | None]
    ) -> None:
        if not self._leave():
            return
        with self._outside(scr):
            try:
                shown = action(row)
            except (EOFError, KeyboardInterrupt):
                shown = "cancelled"
        self.refresh(stale=True)
        self.status = shown or ""

    def _new(self, scr: Any, current: Row | None = None) -> None:
        """Start a new session, attach to it, and then select its row."""
        if not self._leave():
            return
        choices = self._project_choices(current)
        with self._outside(scr):
            shown, sid = self.actions.compose(
                lambda: self.found, project_choices=choices
            )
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
        if not self._leave():
            return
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
        picking = self.picked is not None
        if picking and PICK_TOP in self._targets(shown):
            # The target of the top level, if the account has no root session.
            mark = curses.A_REVERSE if self.selected == PICK_TOP else 0
            lines.append(([(f"  {PICK_TOP}", 0)], mark, None))
        elif not shown or not (self.text or self._open_rows()):
            empty = "no open sessions" if not self.text else "no match"
            lines.append(([(empty, 0)], 0, None))
        for r in shown:
            title = self._heading(r)
            if title is not None and title != heading:
                heading = title
                lines.append(([(title, 0)], curses.A_BOLD, None))
            bold = curses.A_BOLD if r.session_id == self.picked else 0
            lines.append((self._line(r, status_width, width), bold, r))
        body = max(1, height - 3)
        at = next(
            (i for i, (_, _, r) in enumerate(lines) if r is not None and r is current),
            0,
        )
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
        if picking:
            moving = self._title_of(self.picked or "")
            where = self._target_label(current)
            note = _clean(f"moving {moving}: enter puts it under {where}")
        waiting = [m for m in self.marks if m.waits]
        if waiting and not picking:
            last = waiting[-1]
            sid = last.row.session_id
            count = f"{sid[:8]} is done in {self._left(last)}s · u undo"
            note = f"{note} · {count}" if note else count
        if self._refreshing():
            note = f"{note} · {REFRESHING}" if note else REFRESHING
        with self._lock:
            searching = self._searching
        if searching:
            note = f"{note} · {SEARCHING}" if note else SEARCHING
        _put(scr, height - 2, 0, note, curses.A_BOLD, width)
        if self.editing:
            _put(scr, height - 1, 0, f"/{self.text}", 0, width)
            used = len(self.text) + 1
            _put(scr, height - 1, used, f"   {EDIT_FOOTER}", curses.A_DIM, width)
        else:
            footer = TREE_FOOTER if self.tree_mode else FOOTER
            if picking:
                footer = PICK_FOOTER
            _put(scr, height - 1, 0, footer, curses.A_DIM, width)
        scr.refresh()

    def _left(self, mark: _Mark) -> int:
        """The seconds until the write of a mark that waits, rounded up."""
        due = mark.due if mark.due is not None else 0.0
        return max(0, math.ceil(due - self.clock()))

    def _heading(self, r: Row) -> str | None:
        """The heading of the part of the list that has the row, or None for
        the tree of projects."""
        if r.session_id in self.search_ids:
            return SEARCH_TITLE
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
        color = self._color(status_color(label))
        mark = next(
            (m for m in self.marks if m.waits and m.row.session_id == r.session_id),
            None,
        )
        if mark is not None:
            label = f"done in {self._left(mark)}s"[:status_width]
            color = grey
        left = [
            ("» " if r.session_id == self.picked else "  ", 0),
            (cells[0][:8], grey if no_job or done_root else 0),
            ("  ", 0),
            (label, color),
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
        grey = self._color("grey")
        if r.snippet:
            middle += _snippet_segments(r.snippet, room - len(title), grey)
        else:
            note = _clean(cells[5])
            if note and room - len(title) > 2:
                middle.append((f"  {note}"[: room - len(title)], grey))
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
        # The sessions under a picked-up session move with it, collapsed.
        expanded = sid in self._expanded() and sid != self.picked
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
        requests = [s["state"]["requests"] for s in under if "requests" in s["state"]]
        if requests:
            total = sum(r["outstanding"] for r in requests)
            urgent = sum(r["urgent"] for r in requests)
            blocked = sum(r["blocked"] for r in requests)
            summary += [(" · ", 0), (f"{total} asked", self._color("yellow"))]
            if urgent:
                summary.append((f" !{urgent}", self._color("red")))
            if blocked:
                summary.append((f" B{blocked}", self._color("yellow")))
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
            and r.session_id != self.picked
        ):
            tags.append((f"via {projects.ref_label(via)[:24]}", "grey"))
        if r.harness != registry.DEFAULT:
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


def _ref(summary: SessionSummary) -> ProjectRef:
    """The `ProjectRef` of a session, with its title if it has one."""
    ref = ProjectRef(harness=summary["harness"], session_id=summary["session_id"])
    title = summary["metadata"].get("title")
    if title:
        ref["title"] = title
    return ref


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


def _snippet_segments(snippet: str, room: int, color: int) -> list[tuple[str, int]]:
    """The segments of a snippet in the note column, in `room` characters:
    the match in bold."""
    head, _, rest = snippet.partition(SNIPPET_START)
    match, _, tail = rest.partition(SNIPPET_END)
    parts = [("  " + _clean(head), color), (_clean(match), color | curses.A_BOLD)]
    parts.append((_clean(tail), color))
    out: list[tuple[str, int]] = []
    for text, attr in parts:
        if room <= 0:
            break
        if text:
            out.append((text[:room], attr))
            room -= len(text[:room])
    return out


def load_rows(
    state: State,
    drivers: Mapping[str, Driver],
    host: str,
    sessions: Callable[[], list[SessionSummary]],
    remotes: Callable[[], Mapping[str, Remote]] | None = None,
) -> list[Row]:
    """The rows of `sessions`, with the local state of each driver. `state`
    is the state of this thread."""
    local = {h: (_local(d, state), d.local_copies()) for h, d in drivers.items()}
    return rows(sessions(), local, host, remotes() if remotes is not None else None)


def _local(driver: Driver, state: State) -> dict[str, Live]:
    """`driver.local(state)`. A plugin can easily use `ctx.state` in
    `local`, for example through `live`, and SQLite then gives an error
    that does not name the plugin."""
    try:
        return driver.local(state)
    except sqlite3.ProgrammingError as exc:
        if state is driver.context().state:
            raise
        raise RuntimeError(
            f"{driver.harness}: the driver's local() failed in a thread that "
            "cannot use ctx.state; use its state argument (see Driver.local "
            f"in harness_api): {exc}"
        ) from exc


@dataclass
class Source:
    """The rows of the list: from the server and this host (`load`), or
    from the saved server list and this host (`saved`)."""

    # The state of the main thread, for `saved`.
    state: State
    drivers: Mapping[str, Driver]
    host: str
    # The state key of the saved list (`SAVED_LIST`).
    key: str
    sessions: Callable[[], list[SessionSummary]]
    # `GET /hosts`.
    hosts: Callable[[], list[dict[str, Any]]]
    remotes: Callable[[Sequence[Mapping[str, Any]]], Mapping[str, Remote]]
    # The hosts of the last list (`GET /hosts`).
    records: Sequence[Mapping[str, Any]] = ()

    def load(self) -> list[Row]:
        """Read the server first, then this host, so that the local state is
        not older than the server's list. Then save the server's list. This
        can run in a thread, and a connection to the state database works
        only in the thread that opened it."""
        found = self.sessions()
        records = self.hosts()
        self.records = records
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
        self.records = records
        return self._rows(self.state, found, records)

    def rows_of(self, found: list[SessionSummary]) -> list[Row]:
        """The rows of sessions that the list did not read, for example the
        results of a search, with the state of this host now. Only in the
        main thread."""
        return self._rows(self.state, found, self.records)

    def _rows(
        self,
        state: State,
        found: list[SessionSummary],
        records: Sequence[Mapping[str, Any]],
    ) -> list[Row]:
        return load_rows(
            state, self.drivers, self.host, lambda: found, lambda: self.remotes(records)
        )
