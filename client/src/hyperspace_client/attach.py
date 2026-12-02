"""`hyperspace attach`: a list of the open sessions of the account. The user
selects a session, and the terminal connects to it in Claude Code (see the
attach spec)."""

from __future__ import annotations

import curses
import logging
import os
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from hyperspace_client.adapters.claude_code import ClaudeCode, LocalRun
from hyperspace_client.api import ApiError
from hyperspace_client.launcher import Launcher
from hyperspace_client.reach import Remote, Way, argv, pin
from hyperspace_client.state import State
from hyperspace_client.status import printable
from hyperspace_client.sync import Context
from hyperspace_client.teleport import TeleportError, restore
from hyperspace_protocol import SessionSummary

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

# The action of a row (see "Actions" in the attach spec).
ATTACH = "attach"
TERMINAL = "terminal"
RESUME = "resume"
RESTORE = "restore"
BRING_HERE = "bring"
REMOTE = "remote"
CONFLICTED = "conflicted"

# Seconds between two reads of the server's list.
REFRESH = 10.0
# The longest wait for the job of a resume to show in the registry.
JOB_WAIT = 10.0
# The sort key and the cells of a row: session, status, where, age, title,
# note (`status_row` in the CLI).
Cells = tuple[int, float, list[str]]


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

    def local_label(self) -> str:
        """The local state of a row in the first group."""
        if self.action == CONFLICTED:
            label = "conflicted"
        elif self.local is None:
            label = "no job" if self.action == RESUME else "no local copy"
        elif self.local.kind == "running":
            label = "job running"
        elif self.local.kind == "stopped":
            label = "job stopped"
        else:
            label = f"in terminal (pid {self.local.pid})"
        if self.holder is not None:
            label += f"; stale: {self.holder} holds the lease"
        return label

    def where(self, cell: str) -> str:
        """The place that the row shows. `cell` is the where cell of
        `status_row`."""
        return self.local_label() if self.group == HERE else cell


def rows(
    sessions: Sequence[SessionSummary],
    local: Mapping[str, LocalRun],
    transcripts: Collection[str],
    host: str,
    remotes: Mapping[str, Remote] | None = None,
) -> list[Row]:
    """The row of each session. `local` is `ClaudeCode.local_runs()`,
    `transcripts` the session ids with a local transcript, and `remotes` the
    ways to reach each other host."""
    out: list[Row] = []
    for s in sessions:
        sid = s["session_id"]
        state = s["state"]
        lease = state["lease"]
        holder = lease.get("host")
        run = local.get(sid)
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
            action = RESUME if sid in transcripts else RESTORE
        elif free:
            action = BRING_HERE
        else:
            action = REMOTE
        remote = None
        if action == REMOTE and other is not None and remotes is not None:
            remote = remotes.get(other)
        out.append(Row(s, group, action, run, other, remote))
    return out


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


def run_attach(argv: list[str], cwd: str) -> int:
    """Run `claude attach` in this terminal. Claude Code puts the terminal in
    raw mode, but a Ctrl+C before that must not stop this command while the
    attach continues. A handler, not SIG_IGN, because the child inherits an
    ignored signal."""
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        return subprocess.run(argv, cwd=cwd, check=False).returncode
    finally:
        signal.signal(signal.SIGINT, previous)


@dataclass
class Actions:
    """The actions of the rows. Each action runs in the normal terminal, not
    in curses, because it can ask questions and Claude Code takes the
    terminal."""

    ctx: Context
    adapter: ClaudeCode
    launcher: Launcher
    claude: str
    # The directory of the command: the last choice for a workspace.
    cwd: str
    ask: Callable[[str], str] = input
    say: Callable[[str], None] = print
    run: Callable[[list[str], str], int] = run_attach
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    # Remote attach: off, the kube context, and the way that the user
    # selected for a host in this run.
    no_remote: bool = False
    kube_context: str | None = None
    chosen: dict[str, Way] = field(default_factory=dict[str, Way])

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
            return (
                f"{sid[:8]} runs in a terminal (pid {row.local.pid}); "
                "Claude Code cannot attach to it"
            )
        if row.action == CONFLICTED:
            return (
                f"{sid[:8]} is conflicted: see `hyperspace show {sid}`; "
                "`hyperspace fork` continues one branch under a new id"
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
        command = argv(way, row.remote.client, row.session_id, self.kube_context)
        # The host sent these values. The user confirms them once, and again
        # when they change.
        key = f"remote-attach:{row.holder}"
        pinned = pin(way, row.remote.client)
        if not row.remote.local and self.ctx.state.get(key) != pinned:
            self.tell(f"{row.session_id} {row.title}")
            self.tell(f"{row.holder} holds the lease. To attach there, run:")
            self.tell(f"    {shlex.join(command)}")
            if self.ctx.state.get(key) is not None:
                self.tell(f"{row.holder} sent a different way or client before.")
            if self.query("run it? [y/N] ").strip() != "y":
                return "cancelled"
            self.ctx.state.put(key, pinned)
        code = self.run(command, self.cwd)
        if code == 0:
            return None
        if way.via == "ssh" and code == 255:
            return f"{way.label()}: cannot connect (status 255)"
        return f"{way.label()} exited with status {code}"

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
    "↑↓ pgup pgdn move · enter attach · t tail · T teleport · v via · / filter"
    " · s sort · r refresh · q quit"
    " · in Claude Code, ctrl+z comes back here"
)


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
    loaded_at: float = float("-inf")
    clock: Callable[[], float] = time.monotonic

    def run(self) -> int:
        with _stderr_level(logging.CRITICAL + 1):
            return curses.wrapper(self._main)

    def visible(self) -> list[Row]:
        text = self.text.lower()
        found = [r for r in self.found if not text or self._matches(r, text)]
        return ordered(found, self.cells, self.by_time)

    def _matches(self, r: Row, text: str) -> bool:
        """`text` is the start of the session id, or is in the status, the
        place, the title or the note. The age changes with time, so the filter
        does not use it."""
        if r.session_id.startswith(text):
            return True
        _, _, cells = self.cells(r.summary)
        fields = (cells[1], r.where(cells[2]), r.title, cells[5])
        return any(text in f.lower() for f in fields)

    def reload(self) -> None:
        try:
            self.found = self.load()
        except (ApiError, httpx.HTTPError, OSError) as exc:
            self.status = f"cannot read the list: {exc}"
        self.loaded_at = self.clock()

    def _main(self, scr: Any) -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        curses.set_escdelay(25)
        scr.timeout(1000)
        self.reload()
        while True:
            if self.clock() - self.loaded_at >= REFRESH:
                self.reload()
            shown = self.visible()
            current = self._current(shown)
            self._draw(scr, shown, current)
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
            elif key == ord("s"):
                self.by_time = not self.by_time
            elif key == ord("r"):
                self.status = ""
                self.reload()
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
        with _stderr_level(logging.WARNING):
            try:
                yield
            finally:
                scr.clear()
                scr.refresh()

    def _enter(self, scr: Any, row: Row) -> None:
        shown = self.actions.message(row)
        if shown is None:
            with self._outside(scr):
                shown = self.actions.do(row)
            self.reload()
        self.status = shown or ""

    def _outside_action(
        self, scr: Any, row: Row, action: Callable[[Row], str | None]
    ) -> None:
        with self._outside(scr):
            try:
                shown = action(row)
            except (EOFError, KeyboardInterrupt):
                shown = "cancelled"
        self.reload()
        self.status = shown or ""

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
                key = scr.get_wch()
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
        lines: list[tuple[str, int, Row | None]] = []
        group = None
        for r in shown:
            if r.group != group:
                group = r.group
                lines.append((GROUP_TITLES[group], curses.A_BOLD, None))
            lines.append((self._line(r), 0, r))
        if not shown:
            lines.append(("no open sessions" if not self.text else "no match", 0, None))
        body = max(1, height - 3)
        at = next((i for i, (_, _, r) in enumerate(lines) if r is current), 0)
        top = max(0, at - body + 1)
        head = f"hyperspace attach · {len(self.found)} open sessions"
        head += " · by last message" if self.by_time else " · by status"
        if self.text:
            head += f" · filter: {self.text}"
        _put(scr, 0, 0, head, curses.A_DIM, width)
        for y, (line, attr, r) in enumerate(lines[top : top + body], start=1):
            if r is not None and r is current:
                attr |= curses.A_REVERSE
            _put(scr, y, 0, line, attr, width)
        _put(scr, height - 2, 0, self.status, curses.A_BOLD, width)
        _put(scr, height - 1, 0, FOOTER, curses.A_DIM, width)
        scr.refresh()

    def _line(self, r: Row) -> str:
        _, _, cells = self.cells(r.summary)
        where = r.where(cells[2])
        way = self.actions.way(r)
        if way is not None:
            where = f"{where} · via {way.via}"
        return (
            f"  {cells[0][:8]}  {cells[1][:24]:<24}  {where[:36]:<36}  "
            f"{cells[3]:>5}  {cells[4]}  {cells[5]}"
        )


def _put(scr: Any, y: int, x: int, text: str, attr: int, width: int) -> None:
    """Write one line of text that fits the screen. Text from the server can
    hold escape sequences and line breaks. Curses raises an error for a write
    to the last cell of the screen, after it writes the text."""
    text = " ".join(printable(text).split("\n")).replace("\t", " ")
    try:
        scr.addnstr(y, x, text, max(0, width - x - 1), attr)
    except curses.error:
        pass


def load_rows(
    state: State,
    adapter: ClaudeCode,
    host: str,
    sessions: Callable[[], list[SessionSummary]],
    remotes: Callable[[], Mapping[str, Remote]] | None = None,
) -> list[Row]:
    continued = state.continued_from(adapter.harness)
    return rows(
        sessions(),
        adapter.local_runs(continued),
        adapter.transcript_index(),
        host,
        remotes() if remotes is not None else None,
    )
