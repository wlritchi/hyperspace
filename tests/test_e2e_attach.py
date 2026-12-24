# vim: filetype=python
"""`hyperspace attach`: the rows of the list, the local state of sessions,
the actions, and the keys of the list."""

from __future__ import annotations

import curses
import json
import os
import pty
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from _hs import FakeClaude, Server, context, make_server, prompt, text_reply
from hyperspace_client import attach, cli, projects, reach
from hyperspace_client.attach import (
    ATTACH,
    BRING,
    BRING_HERE,
    CONFLICTED,
    HERE,
    OTHER,
    REMOTE,
    RESTORE,
    RESUME,
    TERMINAL,
    Actions,
    Picker,
    Row,
)
from hyperspace_client.builtin.agy import driver as agy_driver
from hyperspace_client.builtin.claude_code import launcher as launcher_mod
from hyperspace_client.builtin.claude_code.adapter import LocalRun
from hyperspace_client.builtin.claude_code.launcher import Launcher, as_live
from hyperspace_client.cli import status_row
from hyperspace_client.config import Config
from hyperspace_client.launch_common import RunResult
from hyperspace_client.reach import SSH, Remote, Way
from hyperspace_client.state import State
from hyperspace_client.sync import Context, Syncer, register_host
from hyperspace_client.teleport import send
from hyperspace_client.typeahead import Question, Typeahead
from hyperspace_protocol import SessionSummary

H = "claude-code"
WS = "/home/user/project"
needs_proc = pytest.mark.skipif(
    not Path("/proc/self/stat").exists(), reason="needs /proc"
)


def summary(
    lease: dict[str, Any], state: str = "normal", **metadata: Any
) -> SessionSummary:
    lease.setdefault("since", "2026-11-29T10:00:00Z")
    return {
        "harness": H,
        "session_id": str(uuid.uuid4()),
        "metadata": {"workspace": WS, **metadata},
        "state": {"state": state, "lease": lease},  # pyright: ignore[reportReturnType]
    }


def rows(
    sessions: Sequence[SessionSummary],
    local: Mapping[str, LocalRun],
    transcripts: Collection[str],
    host: str,
    remotes: Mapping[str, Remote] | None = None,
) -> list[Row]:
    """`attach.rows` with the local state of the default harness only."""
    runs = {sid: as_live(run) for sid, run in local.items()}
    return attach.rows(sessions, {H: (runs, transcripts)}, host, remotes)


# --- Rows ------------------------------------------------------------------------


def test_rows_give_each_session_its_group_and_action() -> None:
    held = summary({"state": "held", "host": "laptop"})
    gone = summary({"state": "held", "host": "laptop"})
    running = summary({"state": "held", "host": "laptop"})
    stopped = summary({"state": "held", "host": "laptop"})
    terminal = summary({"state": "held", "host": "laptop"})
    free = summary({"state": "free"})
    reserved = summary({"state": "reserved", "host": "laptop"})
    elsewhere = summary({"state": "reserved", "host": "agent-1"})
    remote = summary({"state": "held", "host": "agent-1"})
    stale = summary({"state": "held", "host": "agent-1"})
    conflicted = summary({"state": "held", "host": "laptop"}, state="conflicted")
    local = {
        running["session_id"]: LocalRun("running", "aaaa1111", 10),
        stopped["session_id"]: LocalRun("stopped", "bbbb2222"),
        terminal["session_id"]: LocalRun("terminal", None, 12),
        stale["session_id"]: LocalRun("running", "cccc3333", 13),
    }
    transcripts = {held["session_id"]}
    found = rows(
        [
            held,
            gone,
            running,
            stopped,
            terminal,
            free,
            reserved,
            elsewhere,
            remote,
            stale,
            conflicted,
        ],
        local,
        transcripts,
        "laptop",
    )
    got = {r.session_id: (r.group, r.action, r.holder) for r in found}
    assert got == {
        held["session_id"]: (HERE, RESUME, None),
        gone["session_id"]: (HERE, RESTORE, None),
        running["session_id"]: (HERE, ATTACH, None),
        stopped["session_id"]: (HERE, ATTACH, None),
        terminal["session_id"]: (HERE, TERMINAL, None),
        free["session_id"]: (BRING, BRING_HERE, None),
        reserved["session_id"]: (BRING, BRING_HERE, None),
        elsewhere["session_id"]: (OTHER, REMOTE, "agent-1"),
        remote["session_id"]: (OTHER, REMOTE, "agent-1"),
        stale["session_id"]: (HERE, ATTACH, "agent-1"),
        conflicted["session_id"]: (HERE, CONFLICTED, None),
    }
    labels = {r.session_id: r.local_label() for r in found}
    assert labels[held["session_id"]] == "no job"
    assert labels[gone["session_id"]] == "no local copy"
    assert labels[terminal["session_id"]] == "in terminal (pid 12)"
    assert labels[stale["session_id"]] == (
        "job running; stale: agent-1 holds the lease"
    )


def test_rows_are_ordered_by_group_then_as_ls() -> None:
    other = summary({"state": "held", "host": "agent-1"})
    bring = summary({"state": "free"})
    older = summary({"state": "held", "host": "laptop"})
    newer = summary({"state": "held", "host": "laptop"})
    older["state"]["last_append"] = "2026-11-29T09:00:00Z"
    newer["state"]["last_append"] = "2026-11-29T10:00:00Z"
    found = rows([other, bring, older, newer], {}, set(), "laptop")
    order = attach.ordered(found, lambda s: status_row(s, 0.0, 1800))
    assert [r.session_id for r in order] == [
        newer["session_id"],
        older["session_id"],
        bring["session_id"],
        other["session_id"],
    ]


# --- Local runs --------------------------------------------------------------------


def proc_start(pid: int) -> str:
    stat = Path(f"/proc/{pid}/stat").read_text()
    return stat[stat.rfind(")") + 2 :].split()[19]


def register(root: Path, **record: Any) -> None:
    """Register this test process as a live Claude Code process."""
    sessions = root / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    record.setdefault("procStart", proc_start(os.getpid()))
    (sessions / f"{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), **record})
    )


def job(root: Path, short: str, sid: str, **extra: Any) -> Path:
    directory = root / "jobs" / short
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "state.json"
    path.write_text(json.dumps({"sessionId": sid, **extra}))
    return path


def conversation(fake: FakeClaude, sid: str | None = None) -> str:
    path = fake.transcript(WS, sid)
    fake.write(path, prompt("hi"), text_reply())
    return path.stem


@needs_proc
def test_local_runs_tell_running_stopped_and_terminal(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path / "claude")
    running = conversation(fake)
    stopped = conversation(fake)
    job(fake.root, running[:8], running)
    job(fake.root, stopped[:8], stopped)
    register(fake.root, sessionId=running, kind="bg", jobId=running[:8])
    runs = fake.adapter.local_runs()
    assert runs[running] == LocalRun("running", running[:8], os.getpid())
    assert runs[stopped] == LocalRun("stopped", stopped[:8])

    terminal = conversation(fake)
    register(fake.root, sessionId=terminal, kind="interactive")
    assert fake.adapter.local_runs()[terminal] == LocalRun(
        "terminal", None, os.getpid()
    )


@needs_proc
@pytest.mark.parametrize("registered", ["first", "current"])
def test_a_job_that_continued_in_another_session_shows_only_on_it(
    tmp_path: Path, registered: str
) -> None:
    # The job started in its first session, then continued in a new session
    # (`/clear` or `/resume` in the job). Its name stays the short id of the
    # first session, but `claude attach` shows the current session.
    fake = FakeClaude(tmp_path / "claude")
    first = conversation(fake)
    current = conversation(fake)
    short = first[:8]
    path = job(fake.root, short, first, resumeSessionId=current)
    sid = first if registered == "first" else current
    register(fake.root, sessionId=sid, kind="bg", jobId=short)
    runs = fake.adapter.local_runs()
    assert runs.get(current) == LocalRun("running", short, os.getpid())
    assert first not in runs
    # When the job stops, it is still a job of the current session only.
    (fake.root / "sessions" / f"{os.getpid()}.json").unlink()
    runs = fake.adapter.local_runs()
    assert runs.get(current) == LocalRun("stopped", short)
    assert first not in runs
    # A `linkScanPath` that names the first transcript makes the session of
    # the job not known: it shows on no session.
    state = json.loads(path.read_text())
    state["linkScanPath"] = str(fake.transcript(WS, first))
    path.write_text(json.dumps(state))
    assert fake.adapter.local_runs() == {}


# --- Actions -----------------------------------------------------------------------


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    s = make_server(tmp_path / "server")
    yield s
    s.close()


@pytest.fixture
def fake(tmp_path: Path) -> FakeClaude:
    return FakeClaude(tmp_path / "claude")


@pytest.fixture
def ctx(server: Server, fake: FakeClaude, tmp_path: Path) -> Iterator[Context]:
    c = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    yield c
    c.state.close()


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class Bg:
    """A fake `claude --bg --resume`: it makes the job and registers this
    test process as the job's process, as Claude Code 2.1.301 does (A-1)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        self.calls.append(argv)
        sid = argv[argv.index("--resume") + 1]
        job(self.root, sid[:8], sid, state="blocked", detail="idle")
        register(self.root, sessionId=sid, kind="bg", jobId=sid[:8])
        return RunResult(0, f"backgrounded · {sid[:8]}")


class Terminal:
    """The answers of the user, the output, and the `claude attach` runs."""

    def __init__(self, *answers: str, picks: Sequence[str] = ()) -> None:
        self.answers = list(answers)
        # The keys for each typeahead question.
        self.picks = list(picks)
        self.said: list[str] = []
        self.attached: list[tuple[list[str], str]] = []

    def ask(self, question: str) -> str:
        self.said.append(question)
        return self.answers.pop(0)

    def choose(self, question: Question) -> str | None:
        self.said.append(question.title)
        state = Typeahead(question)
        for key in self.picks.pop(0):
            done = state.press(key)
            if state.error:
                self.said.append(state.error)
            if done:
                return state.result
        raise AssertionError(f"no result for {question.title}")

    def say(self, text: str) -> None:
        self.said.append(text)

    def run(self, argv: list[str], cwd: str) -> int:
        self.attached.append((argv, cwd))
        return 0


def launcher(ctx: Context, fake: FakeClaude, clock: Clock | None = None) -> Launcher:
    clock = clock or Clock()
    return Launcher(
        ctx,
        fake.adapter,
        "claude",
        60,
        None,
        run_claude=Bg(fake.root),
        sleep=clock.sleep,
        clock=clock,
    )


def launcher_of(a: Actions) -> Launcher:
    return cast(Launcher, a.drivers[H])


def actions(ctx: Context, fake: FakeClaude, term: Terminal, cwd: Path) -> Actions:
    clock = Clock()
    return Actions(
        ctx,
        {H: launcher(ctx, fake, clock)},
        str(cwd),
        ask=term.ask,
        say=term.say,
        choose=term.choose,
        run=term.run,
        sleep=clock.sleep,
        clock=clock,
    )


def synced(ctx: Context, fake: FakeClaude, workspace: Path | None = None) -> str:
    ws = str(workspace) if workspace else WS
    path = fake.transcript(ws)
    fake.write(path, prompt("hi", cwd=ws), text_reply())
    found = fake.adapter.session_for_transcript(path)
    assert found is not None
    Syncer(ctx, found, ws).run()
    return found.session_id


def row_of(ctx: Context, fake: FakeClaude, sid: str) -> Row:
    found = attach.load_rows(
        ctx.state,
        {H: launcher(ctx, fake)},
        ctx.host,
        lambda: list(ctx.api.all_sessions(None, open="1")),
    )
    return next(r for r in found if r.session_id == sid)


@needs_proc
def test_a_session_with_no_job_resumes_with_no_prompt_and_attaches(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sid = synced(ctx, fake, workspace)
    row = row_of(ctx, fake, sid)
    assert row.action == RESUME
    term = Terminal()
    a = actions(ctx, fake, term, tmp_path)
    assert a.do(row) is None
    bg = launcher_of(a).run_claude
    assert isinstance(bg, Bg)
    assert bg.calls[0][-3:] == ["--bg", "--resume", sid]
    assert term.attached == [(["claude", "attach", sid[:8]], str(workspace))]


def test_a_failed_resume_shows_the_launcher_reason(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sid = synced(ctx, fake, workspace)
    bad = fake.root / "jobs" / sid[:8] / "state.json"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"\0" * 32)
    term = Terminal()
    message = actions(ctx, fake, term, tmp_path).do(row_of(ctx, fake, sid))
    assert message is not None
    assert message.startswith(f"{sid[:8]}: not resumed: the job state {bad}")
    assert term.attached == []


def test_a_resume_that_would_open_the_session_of_a_moved_job_is_refused(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    # The job `<sid short>` continues another session after a `/clear` in
    # it, and has a worktree, so the launcher does not remove it. Claude
    # Code would wake it into the other session.
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sid = synced(ctx, fake, workspace)
    other = conversation(fake)
    state = job(
        fake.root,
        sid[:8],
        sid,
        state="stopped",
        resumeSessionId=other,
        worktreePath=str(workspace),
    )
    row = row_of(ctx, fake, sid)
    assert row.action == RESUME
    term = Terminal()
    a = actions(ctx, fake, term, tmp_path)
    message = a.do(row)
    assert message == (
        f"{sid[:8]}: not resumed: its job {sid[:8]} now continues the session"
        f" {other} and has a worktree, so a resume would open that session; to"
        f" resume this session, remove the job (claude rm {sid[:8]})"
    )
    bg = launcher_of(a).run_claude
    assert isinstance(bg, Bg)
    assert bg.calls == []
    assert json.loads(state.read_text())["resumeSessionId"] == other
    assert term.attached == []


@needs_proc
def test_a_stopped_job_is_attached_not_resumed(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sid = synced(ctx, fake, workspace)
    job(fake.root, sid[:8], sid, state="stopped")
    row = row_of(ctx, fake, sid)
    assert row.action == ATTACH
    term = Terminal()
    a = actions(ctx, fake, term, tmp_path)
    assert a.do(row) is None
    assert launcher_of(a).run_claude.calls == []  # pyright: ignore[reportFunctionMemberAccess]
    assert term.attached == [(["claude", "attach", sid[:8]], str(workspace))]


def other_host(server: Server, tmp_path: Path) -> tuple[Context, FakeClaude]:
    fake = FakeClaude(tmp_path / "agent-claude")
    return context(server.api("agent"), tmp_path / "agent-state", fake, "agent-1"), fake


@needs_proc
def test_a_free_session_is_restored_into_the_chosen_workspace(
    ctx: Context, fake: FakeClaude, server: Server, tmp_path: Path
) -> None:
    agent, agent_fake = other_host(server, tmp_path)
    sid = synced(agent, agent_fake)
    agent.api.grant(H, sid, "laptop")
    send(agent, agent_fake.adapter, sid, None)
    row = row_of(ctx, fake, sid)
    assert (row.group, row.action) == (BRING, BRING_HERE)
    workspace = tmp_path / "work"
    workspace.mkdir()
    term = Terminal(str(workspace))
    assert actions(ctx, fake, term, tmp_path).do(row) is None
    assert ctx.api.state(H, sid)["lease"]["host"] == "laptop"
    assert fake.adapter.find_transcripts(sid)
    assert term.attached[0][0] == ["claude", "attach", sid[:8]]
    agent.state.close()


def test_a_live_session_of_another_host_shows_the_teleport_command(
    ctx: Context, fake: FakeClaude, server: Server, tmp_path: Path
) -> None:
    agent, agent_fake = other_host(server, tmp_path)
    sid = synced(agent, agent_fake)
    agent.api.grant(H, sid, "laptop")
    agent.api.heartbeat(
        {"sessions": [{"harness": H, "session_id": sid}], "interval": 60}
    )
    row = row_of(ctx, fake, sid)
    assert row.action == REMOTE
    term = Terminal("")
    assert actions(ctx, fake, term, tmp_path).do(row) is None
    assert f"    hyperspace teleport {sid} --to laptop" in term.said
    assert not any("steal" in line for line in term.said)
    assert ctx.api.state(H, sid)["lease"]["host"] == "agent-1"
    agent.state.close()


@needs_proc
def test_a_session_of_a_host_that_is_gone_can_be_stolen(
    ctx: Context, fake: FakeClaude, server: Server, tmp_path: Path
) -> None:
    agent, agent_fake = other_host(server, tmp_path)
    sid = synced(agent, agent_fake)
    agent.api.grant(H, sid, "laptop")
    workspace = tmp_path / "work"
    workspace.mkdir()
    term = Terminal("agent-1", str(workspace))
    assert actions(ctx, fake, term, tmp_path).do(row_of(ctx, fake, sid)) is None
    assert ctx.api.state(H, sid)["lease"]["host"] == "laptop"
    assert term.attached[0][0] == ["claude", "attach", sid[:8]]
    agent.state.close()


def test_a_steal_needs_the_name_of_the_host(
    ctx: Context, fake: FakeClaude, server: Server, tmp_path: Path
) -> None:
    agent, agent_fake = other_host(server, tmp_path)
    sid = synced(agent, agent_fake)
    agent.api.grant(H, sid, "laptop")
    term = Terminal("y")
    assert actions(ctx, fake, term, tmp_path).do(row_of(ctx, fake, sid)) is None
    assert ctx.api.state(H, sid)["lease"]["host"] == "agent-1"
    assert term.attached == []
    agent.state.close()


def test_a_stale_copy_needs_a_confirmation(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    run = as_live(LocalRun("running", "aaaa1111", 10))
    row = rows([summary({"state": "held", "host": "agent-1"})], {}, set(), "laptop")[0]
    row = Row(row.summary, HERE, ATTACH, run, "agent-1")
    term = Terminal("n")
    assert actions(ctx, fake, term, tmp_path).do(row) == "cancelled"
    assert term.attached == []


def test_rows_with_no_action_give_a_message(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    s = summary({"state": "held", "host": "laptop"})
    a = actions(ctx, fake, Terminal(), tmp_path)
    terminal = Row(s, HERE, TERMINAL, as_live(LocalRun("terminal", None, 42)))
    assert "pid 42" in (a.message(terminal) or "")
    conflicted = Row(s, HERE, CONFLICTED)
    assert f"hyperspace show {s['session_id']}" in (a.message(conflicted) or "")
    assert a.do(conflicted) == a.message(conflicted)


def test_an_end_of_input_cancels_an_action(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    def eof(question: str) -> str:
        raise EOFError

    row = Row(summary({"state": "free"}), BRING, BRING_HERE)
    a = actions(ctx, fake, Terminal(), tmp_path)
    a.ask = eof
    assert a.do(row) == "cancelled"


# --- The list ----------------------------------------------------------------------


class Screen:
    """A curses window that gives keys from a list."""

    def __init__(self, *keys: int | str | Exception) -> None:
        self.keys = list(keys)
        self.lines: dict[int, str] = {}
        # The attribute of each text that the screen got, by line.
        self.attrs: dict[int, list[tuple[str, int]]] = {}

    def getmaxyx(self) -> tuple[int, int]:
        return 24, 120

    def erase(self) -> None:
        self.lines = {}
        self.attrs = {}

    def clear(self) -> None:
        self.erase()

    def refresh(self) -> None:
        pass

    def timeout(self, delay: int) -> None:
        pass

    def clrtoeol(self) -> None:
        pass

    def addnstr(self, y: int, x: int, text: str, n: int, attr: int = 0) -> None:
        line = self.lines.get(y, "").ljust(x)
        self.lines[y] = line[:x] + text[:n] + line[x + len(text[:n]) :]
        self.attrs.setdefault(y, []).append((text[:n], attr))

    def getch(self) -> int:
        key = self.keys.pop(0)
        assert isinstance(key, int)
        return key

    def get_wch(self) -> int | str:
        key = self.keys.pop(0)
        if isinstance(key, Exception):
            raise key
        return key


class Recorder:
    def __init__(self) -> None:
        self.done: list[str] = []
        self.new_sid: str | None = None

    def message(self, row: Row) -> str | None:
        return None

    def tell(self, text: str) -> None:
        pass

    def do(
        self, row: Row, action: Callable[[Row], str | None] | None = None
    ) -> str | None:
        if action is not None:
            return action(row)
        self.done.append(row.session_id)
        return "done"

    def way(self, row: Row) -> Way | None:
        return row.remote.ways[0] if row.remote is not None else None

    def teleport_steps(self, row: Row) -> str | None:
        self.done.append(f"steps {row.session_id}")
        return None

    def choose_way(self, row: Row) -> str | None:
        self.done.append(f"via {row.session_id}")
        return None

    def compose(
        self, found: Callable[[], list[Row]], project_choices: object = ()
    ) -> tuple[str | None, str | None]:
        self.done.append("new")
        self.project_choices = project_choices
        return None, self.new_sid


@pytest.fixture
def no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The curses calls that need a real terminal."""
    for name in ("curs_set", "set_escdelay", "endwin"):
        monkeypatch.setattr(curses, name, lambda *_: None)


def run_now(work: Callable[[], None]) -> None:
    """Run a read of the list at once, so that a test sees its rows."""
    work()


def picker(found: list[Row], recorder: Recorder) -> Picker:
    return Picker(
        lambda: found,
        recorder,  # pyright: ignore[reportArgumentType]
        lambda s: status_row(s, 0.0, 1800),
        lambda sid: sid,
        run_load=run_now,
    )


@pytest.mark.usefixtures("no_terminal")
def test_the_list_moves_and_acts_on_the_selected_row() -> None:
    found = rows(
        [summary({"state": "held", "host": "laptop"}, title=t) for t in ("a", "b")],
        {},
        set(),
        "laptop",
    )
    recorder = Recorder()
    p = picker(found, recorder)
    shown = attach.ordered(found, p.cells)
    screen = Screen(curses.KEY_DOWN, 10, ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    assert recorder.done == [shown[1].session_id]
    assert p.status == "done"
    assert screen.lines[1] == "This host"


def status(
    status: str, reason: str | None = None, live: str = "live", last: int = 0
) -> SessionSummary:
    """A session on this host with a status, a liveness, and an append at
    `last` minutes past 10:00."""
    s = summary({"state": "held", "host": "laptop"})
    event: dict[str, Any] = {"seq": 1, "status": status}
    if reason is not None:
        event["reason"] = reason
    s["state"]["status"] = event  # pyright: ignore[reportGeneralTypeIssues]
    s["state"]["liveness"] = {  # pyright: ignore[reportGeneralTypeIssues]
        "state": live,
        "host": "laptop",
        "since": "2026-11-29T10:00:00Z",
    }
    s["state"]["last_append"] = f"2026-11-29T10:{last:02d}:00Z"
    return s


@pytest.mark.usefixtures("no_terminal")
def test_s_puts_the_time_of_the_last_message_before_the_status() -> None:
    asked = status("ready", "asked", last=1)
    plain = status("ready", last=0)
    working = status("working", last=2)
    waiting = status("waiting", "pr", last=3)
    interrupted = status("working", live="stopped", last=4)
    idle = status("ready", "idle", last=5)
    found = rows(
        [idle, interrupted, waiting, working, plain, asked], {}, set(), "laptop"
    )
    p = picker(found, Recorder())
    p.refresh()
    by_status = [asked, plain, working, waiting, interrupted, idle]
    assert [r.summary for r in p.visible()] == by_status
    screen = Screen(ord("s"), -1, ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    assert p.by_time
    by_time = [idle, interrupted, waiting, working, asked, plain]
    assert [r.summary for r in p.visible()] == by_time
    assert "by last message" in screen.lines[0]


PALETTE = {"blue": 1, "yellow": 2, "green": 4, "red": 8, "grey": 16}


def test_each_status_has_its_colour() -> None:
    assert attach.status_color("working") == "blue"
    assert attach.status_color("waiting:message, wake pending") == "blue"
    assert attach.status_color("working, unknown since 10:00") == "blue"
    assert attach.status_color("ready:asked") == "yellow"
    assert attach.status_color("ready") == "yellow"
    assert attach.status_color("ready:idle") == "green"
    assert attach.status_color("interrupted") == "red"
    assert attach.status_color("stalled") == "red"
    assert attach.status_color("done, not closed: a task runs") == "grey"
    assert attach.status_color("-") is None


@pytest.mark.usefixtures("no_terminal")
def test_a_row_shows_the_id_status_title_note_tags_and_age() -> None:
    running = status("working", last=1)
    stopped = status("ready", "idle", last=2)
    terminal = status("ready", "asked", last=3)
    gone = status("working", live="stopped", last=4)
    remote = summary({"state": "held", "host": "agent-1"})
    remote["harness"] = "agy"
    for s, title in (
        (running, "Run"),
        (stopped, "Stop"),
        (terminal, "Term"),
        (gone, "Gone"),
        (remote, "Far"),
    ):
        s["metadata"]["title"] = title
    stopped["state"]["status"]["note"] = "Done with the fix"  # pyright: ignore[reportTypedDictNotRequiredAccess]
    local = {
        running["session_id"]: LocalRun("running", "aaaa1111", 10),
        stopped["session_id"]: LocalRun("stopped", "bbbb2222"),
        terminal["session_id"]: LocalRun("terminal", None, 12),
    }
    found = rows([running, stopped, terminal, gone, remote], local, set(), "laptop")
    p = picker(found, Recorder())
    p.palette = PALETTE
    screen = Screen(ord("q"))
    p._main(screen)  # pyright: ignore[reportPrivateUsage]

    def line(s: SessionSummary) -> tuple[str, list[int]]:
        """The text of the row of `s`, and the attributes of its session id
        and its status, with no reverse video."""
        y = next(y for y, t in screen.lines.items() if s["session_id"][:8] in t)
        attrs = [a & ~curses.A_REVERSE for _, a in screen.attrs[y]]
        return screen.lines[y], attrs[1:4:2]

    text, attrs = line(running)
    assert text.startswith(f"  {running['session_id'][:8]}  working      Run  ")
    assert len(text) == 119 and text.endswith("  0s")
    assert attrs == [0, PALETTE["blue"]]
    text, attrs = line(stopped)
    assert "ready:idle   Stop  Done with the fix  " in text
    assert attrs == [PALETTE["grey"], PALETTE["green"]]
    text, attrs = line(terminal)
    assert text.endswith("Term" + " " * 70 + " [in terminal]    0s")
    assert attrs == [0, PALETTE["yellow"]]
    text, attrs = line(gone)
    assert "interrupted  Gone" in text
    assert attrs == [PALETTE["grey"], PALETTE["red"]]
    text, _ = line(remote)
    assert text.endswith(" [agy] [agent-1]     -")
    y = next(y for y, t in screen.lines.items() if "[agent-1]" in t)
    assert ("[agent-1]", PALETTE["grey"]) in screen.attrs[y]


@pytest.mark.usefixtures("no_terminal")
def test_the_filter_keeps_the_rows_whose_title_matches() -> None:
    found = rows(
        [
            summary({"state": "held", "host": "laptop"}, title=t)
            for t in ("Deploy fix", "Review")
        ],
        {},
        set(),
        "laptop",
    )
    recorder = Recorder()
    p = picker(found, recorder)
    screen = Screen(ord("/"), "r", "e", "v", "\n", 10, 27, 27)
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    assert [r.title for r in p.visible()] == ["Deploy fix", "Review"]
    assert recorder.done == [next(r for r in found if r.title == "Review").session_id]


class Steps(Screen):
    """A screen that calls a step for each key. A step returns the key."""

    def __init__(self, *steps: Callable[[], int]) -> None:
        super().__init__()
        self.steps = list(steps)

    def getch(self) -> int:
        return self.steps.pop(0)()

    def text(self) -> str:
        return "\n".join(self.lines[y] for y in sorted(self.lines))


def until(check: Callable[[], bool]) -> int:
    """No key until `check` is true, for at most 5 s."""
    deadline = time.monotonic() + 5
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return -1


def here(title: str) -> SessionSummary:
    return summary({"state": "held", "host": "laptop"}, title=title)


@pytest.mark.usefixtures("no_terminal")
def test_the_list_shows_the_saved_rows_and_moves_while_a_read_waits() -> None:
    """A slow server does not stop the list: the saved rows show at once,
    the keys move, and the rows of the read show when it ends."""
    old = rows([here("old a"), here("old b")], {}, set(), "laptop")
    new = rows([here("new")], {}, set(), "laptop")
    release = threading.Event()

    def load() -> list[Row]:
        assert release.wait(5)
        return new

    p = Picker(
        load,
        Recorder(),  # pyright: ignore[reportArgumentType]
        lambda s: status_row(s, 0.0, 1800),
        lambda sid: sid,
        saved=lambda: old,
    )
    first = attach.ordered(old, p.cells)

    def saved_rows() -> int:
        assert "old a" in screen.text() and "old b" in screen.text()
        assert screen.lines[22] == attach.REFRESHING
        assert p.selected == first[0].session_id
        return curses.KEY_DOWN

    def moved() -> int:
        assert p.selected == first[1].session_id
        assert p.loading()
        release.set()
        return until(lambda: not p.loading())

    def fresh() -> int:
        assert "new" in screen.text() and "old" not in screen.text()
        assert screen.lines.get(22, "") == ""
        return ord("q")

    screen = Steps(saved_rows, moved, fresh)
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]


@pytest.mark.usefixtures("no_terminal")
def test_the_list_shows_again_at_once_after_an_action() -> None:
    """After an action (for example a detach), the list shows the rows that
    it has, and reads the list again in the background."""
    found = rows([here("a")], {}, set(), "laptop")
    reads: list[threading.Event] = []

    def load() -> list[Row]:
        reads.append(threading.Event())
        assert reads[-1].wait(5)
        return found

    recorder = Recorder()
    p = Picker(
        load,
        recorder,  # pyright: ignore[reportArgumentType]
        lambda s: status_row(s, 0.0, 1800),
        lambda sid: sid,
        saved=lambda: found,
    )

    def first_read() -> int:
        until(lambda: len(reads) == 1)
        reads[0].set()
        return until(lambda: not p.loading())

    def after_action() -> int:
        # The first read ended before Enter, so this is the read of the
        # action, and it waits.
        assert recorder.done == [found[0].session_id]
        assert screen.lines[22] == f"done · {attach.REFRESHING}"
        until(lambda: len(reads) == 2)
        reads[1].set()
        return until(lambda: not p.loading())

    def end() -> int:
        assert screen.lines[22] == "done"
        return ord("q")

    screen = Steps(first_read, lambda: 10, after_action, end)
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]


@pytest.mark.usefixtures("no_terminal")
def test_a_failed_read_keeps_the_rows_and_shows_the_error() -> None:
    found = rows([here("a")], {}, set(), "laptop")
    p = picker(found, Recorder())
    p.refresh()
    p.load = lambda: (_ for _ in ()).throw(OSError("network is down"))
    screen = Screen(ord("r"), ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    assert p.found == found
    assert p.status == "cannot read the list: network is down"


@pytest.mark.usefixtures("no_terminal")
def test_a_bug_in_a_read_ends_the_list() -> None:
    """An error that is not a read error is a bug: the list raises it as
    before, and does not hide it in its thread."""

    def load() -> list[Row]:
        raise RuntimeError("bug")

    p = Picker(
        load,
        Recorder(),  # pyright: ignore[reportArgumentType]
        lambda s: status_row(s, 0.0, 1800),
        lambda sid: sid,
    )
    screen = Steps(lambda: until(lambda: not p.loading()))
    with pytest.raises(RuntimeError, match="bug"):
        p._main(screen)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.usefixtures("no_terminal")
def test_a_new_session_is_selected_when_a_read_has_it() -> None:
    sessions = [here("a")]
    recorder = Recorder()
    p = Picker(
        lambda: rows(sessions, {}, set(), "laptop"),
        recorder,  # pyright: ignore[reportArgumentType]
        lambda s: status_row(s, 0.0, 1800),
        lambda sid: sid,
        run_load=run_now,
    )
    new = here("new")
    recorder.new_sid = new["session_id"]

    def start_new() -> int:
        sessions.append(new)
        return ord("n")

    screen = Screen(ord("q"))
    assert p._main(Steps(start_new, lambda: screen.getch())) == 0  # pyright: ignore[reportPrivateUsage]
    assert p.selected == new["session_id"]


def test_the_source_saves_the_list_for_the_next_start(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    """A read in a thread saves the server's list. The saved rows have the
    state of this host at the time of `saved`."""
    sid = synced(ctx, fake, tmp_path)
    source = attach.Source(
        ctx.state,
        {H: launcher(ctx, fake)},
        ctx.host,
        attach.SAVED_LIST.format(ctx.api.cache_identity, "open"),
        lambda: list(ctx.api.all_sessions(None, open="1")),
        ctx.api.hosts,
        lambda records: reach.remotes(records, {}, ["ssh"], ctx.host, lambda _: "/x"),
    )
    assert source.saved() == []
    loaded: list[list[Row]] = []
    thread = threading.Thread(target=lambda: loaded.append(source.load()))
    thread.start()
    thread.join()
    (fresh,) = [r for r in loaded[0] if r.session_id == sid]
    (old,) = [r for r in source.saved() if r.session_id == sid]
    assert old == fresh
    assert old.action == RESUME
    # The local copy is gone: the saved row shows it at once.
    for path in fake.adapter.transcript_index()[sid]:
        path.unlink()
    (old,) = [r for r in source.saved() if r.session_id == sid]
    assert old.action == attach.RESTORE


def test_the_filter_matches_the_place_the_note_and_the_id_prefix() -> None:
    here = summary({"state": "held", "host": "laptop"}, title="a")
    remote = summary({"state": "held", "host": "agent-1"}, title="b")
    noted = summary({"state": "held", "host": "laptop"}, title="c")
    noted["state"]["status"] = {"status": "waiting", "note": "Waits for the CI run"}  # pyright: ignore[reportGeneralTypeIssues]
    found = rows([here, remote, noted], {}, set(), "laptop")
    p = picker(found, Recorder())
    p.refresh()

    def titles(text: str) -> list[str]:
        p.text = text
        return sorted(r.title for r in p.visible())

    assert titles("AGENT-1") == ["b"]
    assert titles("user/project") == ["a", "b", "c"]
    assert titles("no local copy") == ["a", "c"]
    assert titles("ci run") == ["c"]
    assert titles("waiting") == ["c"]
    assert titles(here["session_id"][:8]) == ["a"]
    assert titles(here["session_id"][9:13]) == []


def test_the_filter_puts_the_host_then_the_title_then_the_other_fields_first() -> None:
    """In each group, a row whose host matches comes first, then a row whose
    title matches, then the other rows. The groups and the recently done rows
    keep their places."""
    noted = summary({"state": "held", "host": "agent-1"}, title="noted")
    noted["state"]["status"] = {"status": "waiting", "note": "Waits for beryl"}  # pyright: ignore[reportGeneralTypeIssues]
    titled = summary({"state": "held", "host": "agent-2"}, title="Deploy to beryl")
    hosted = summary({"state": "held", "host": "beryl"}, title="hosted")
    local = summary({"state": "held", "host": "laptop"}, title="local")
    local["state"]["status"] = {"status": "waiting", "note": "beryl is slow"}  # pyright: ignore[reportGeneralTypeIssues]
    done = summary({"state": "held", "host": "laptop"}, title="done on laptop")
    done["state"]["status"] = {"status": "done", "note": "beryl works"}  # pyright: ignore[reportGeneralTypeIssues]
    done_hosted = summary({"state": "held", "host": "beryl"}, title="done on beryl")
    done_hosted["state"]["status"] = {"status": "done"}  # pyright: ignore[reportGeneralTypeIssues]
    found = rows([noted, titled, hosted, local, done, done_hosted], {}, set(), "laptop")
    p = picker(found, Recorder())
    p.refresh()
    p.text = "BERYL"
    assert [r.title for r in p.visible()] == [
        "local",
        "hosted",
        "Deploy to beryl",
        "noted",
        "done on beryl",
        "done on laptop",
    ]


@pytest.mark.usefixtures("no_terminal")
def test_escape_sequences_from_the_server_do_not_reach_the_terminal(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    title = "\x1b]0;owned\x07evil\x1b[2J\ntitle"
    s = summary({"state": "held", "host": "agent-1"}, title=title)
    row = Row(s, OTHER, REMOTE, None, "agent-\x1b[31m1")
    term = Terminal("")
    actions(ctx, fake, term, tmp_path).do(row)
    assert not any("\x1b" in line or "\x07" in line for line in term.said)

    screen = Screen(ord("q"))
    picker([row], Recorder())._main(screen)  # pyright: ignore[reportPrivateUsage]
    assert not any("\x1b" in line or "\n" in line for line in screen.lines.values())
    assert any("evil title" in line for line in screen.lines.values())


# --- Remote attach ----------------------------------------------------------------

LAPTOP2 = Remote((Way(SSH, dest="agent-1.example.ts.net"),), "/opt/hs/bin/hyperspace")


def remote_row(**metadata: Any) -> Row:
    s = summary({"state": "held", "host": "agent-1"}, **metadata)
    (row,) = rows([s], {}, set(), "laptop", {"agent-1": LAPTOP2})
    return row


def test_only_the_rows_of_other_hosts_get_their_ways() -> None:
    here = summary({"state": "held", "host": "laptop"})
    there = summary({"state": "held", "host": "agent-1"})
    other = summary({"state": "held", "host": "agent-2"})
    found = rows(
        [here, there, other],
        {},
        set(),
        "laptop",
        {"agent-1": LAPTOP2, "laptop": LAPTOP2},
    )
    got = {r.session_id: r.remote for r in found}
    assert got == {
        here["session_id"]: None,
        there["session_id"]: LAPTOP2,
        other["session_id"]: None,
    }


def test_a_remote_attach_runs_the_command_after_a_confirmation(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    row = remote_row(title="far")
    term = Terminal("y")
    acts = actions(ctx, fake, term, tmp_path)
    assert acts.do(row) is None
    command = [
        "ssh",
        "-t",
        "-o",
        "ConnectTimeout=10",
        "--",
        "agent-1.example.ts.net",
        (
            'exec "${SHELL:-/bin/sh}" -l -c '
            f"'/opt/hs/bin/hyperspace attach --no-remote {row.session_id}'"
        ),
    ]
    assert term.attached == [(command, str(tmp_path))]
    assert any("ssh -t" in line for line in term.said)
    # The user confirmed this host in this run.
    assert acts.do(remote_row()) is None
    assert len(term.attached) == 2 and term.answers == []


def test_the_confirmation_shows_the_configured_ssh_program(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    wrapped = Remote(LAPTOP2.ways, LAPTOP2.client, ssh=("ssh-wrap", "--agents"))
    s = summary({"state": "held", "host": "agent-1"})
    (row,) = rows([s], {}, set(), "laptop", {"agent-1": wrapped})
    term = Terminal("y")
    assert actions(ctx, fake, term, tmp_path).do(row) is None
    ((command, _),) = term.attached
    assert command[:3] == ["ssh-wrap", "--agents", "-t"]
    assert any(line.strip() == shlex.join(command) for line in term.said)


def test_a_remote_attach_that_the_user_refuses_runs_nothing(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    term = Terminal("")
    assert actions(ctx, fake, term, tmp_path).do(remote_row()) == "cancelled"
    assert term.attached == []


def test_a_changed_way_needs_a_new_confirmation(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    term = Terminal("y")
    assert actions(ctx, fake, term, tmp_path).do(remote_row()) is None
    # The confirmation stays for the next run of the command.
    term = Terminal()
    assert actions(ctx, fake, term, tmp_path).do(remote_row()) is None
    assert len(term.attached) == 1
    moved = Remote((Way(SSH, dest="elsewhere.example.ts.net"),), LAPTOP2.client)
    s = summary({"state": "held", "host": "agent-1"})
    (row,) = rows([s], {}, set(), "laptop", {"agent-1": moved})
    term = Terminal("")
    assert actions(ctx, fake, term, tmp_path).do(row) == "cancelled"
    assert any("different way" in line for line in term.said)
    assert term.attached == []


def test_ways_of_the_local_configuration_need_no_confirmation(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    own = Remote(LAPTOP2.ways, "hyperspace", local=True)
    s = summary({"state": "held", "host": "agent-1"})
    (row,) = rows([s], {}, set(), "laptop", {"agent-1": own})
    term = Terminal()
    assert actions(ctx, fake, term, tmp_path).do(row) is None
    assert len(term.attached) == 1


def test_a_failed_connection_shows_on_the_row(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    term = Terminal("y")
    acts = actions(ctx, fake, term, tmp_path)
    acts.run = lambda argv, cwd: 255
    assert acts.do(remote_row()) == (
        "ssh agent-1.example.ts.net: cannot connect (status 255)"
    )
    acts.run = lambda argv, cwd: 3
    assert acts.do(remote_row()) == "ssh agent-1.example.ts.net exited with status 3"


def test_no_remote_shows_the_teleport_steps(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    row = remote_row()
    term = Terminal("")
    acts = actions(ctx, fake, term, tmp_path)
    acts.no_remote = True
    assert acts.way(row) is None
    assert acts.do(row) is None
    assert term.attached == []
    assert f"    hyperspace teleport {row.session_id} --to laptop" in term.said


def test_the_teleport_steps_stay_available_for_a_remote_row(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    row = remote_row()
    term = Terminal("")
    acts = actions(ctx, fake, term, tmp_path)
    assert acts.do(row, acts.teleport_steps) is None
    assert term.attached == []
    assert f"    hyperspace teleport {row.session_id} --to laptop" in term.said


def test_a_way_that_the_user_selects_needs_a_new_confirmation(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    kube = Way("kubectl", namespace="agents", pod="agent-1-7c9f8")
    s = summary({"state": "held", "host": "agent-1"})
    (row,) = rows(
        [s], {}, set(), "laptop", {"agent-1": Remote((LAPTOP2.ways[0], kube), "hs")}
    )
    term = Terminal("y", "2", "y")
    acts = actions(ctx, fake, term, tmp_path)
    assert acts.do(row) is None
    assert acts.choose_way(row) == "agent-1: via kubectl agents/agent-1-7c9f8"
    assert acts.way(row) == kube
    assert acts.do(row) is None
    assert [argv[0] for argv, _ in term.attached] == ["ssh", "kubectl"]
    assert term.answers == []


@pytest.mark.usefixtures("no_terminal")
def test_the_list_shows_the_host_and_has_keys_for_the_steps_and_the_way() -> None:
    row = remote_row(title="far")
    recorder = Recorder()
    screen = Screen(ord("T"), ord("v"), ord("q"))
    picker([row], recorder)._main(screen)  # pyright: ignore[reportPrivateUsage]
    assert recorder.done == [f"steps {row.session_id}", f"via {row.session_id}"]
    assert any(line.endswith("[agent-1]     -") for line in screen.lines.values())


def test_a_host_registers_its_ways_and_its_rows_get_them(
    ctx: Context, fake: FakeClaude, server: Server, tmp_path: Path
) -> None:
    agent, agent_fake = other_host(server, tmp_path)
    ways = [Way(SSH, dest="agent-1.example.ts.net", port=2222)]
    client = "/opt/hs/bin/hyperspace"
    register_host(agent, force=True, client=client, reach=ways)
    (record,) = [h for h in ctx.api.hosts() if h["name"] == "agent-1"]
    assert record["client"] == client
    assert record["reach"] == [
        {"via": "ssh", "dest": "agent-1.example.ts.net", "port": 2222}
    ]
    sid = synced(agent, agent_fake)
    agent.api.grant(H, sid, "laptop")

    def remotes() -> dict[str, Remote]:
        return reach.remotes(ctx.api.hosts(), {}, ["ssh"], ctx.host, lambda _: "/x")

    found = attach.load_rows(
        ctx.state,
        {H: launcher(ctx, fake)},
        ctx.host,
        lambda: list(ctx.api.all_sessions(None, open="1")),
        remotes,
    )
    (row,) = [r for r in found if r.session_id == sid]
    assert row.remote == Remote(tuple(ways), client, home=str(Path.home()))
    assert reach.remotes(ctx.api.hosts(), {}, ["ssh"], "agent-1", lambda _: "/x") == {}
    agent.state.close()


# --- New session -------------------------------------------------------------------


class NewBg:
    """A fake `claude --bg` with no prompt: it makes an idle job in the
    workspace and registers this test process as its process (N-1)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls: list[tuple[list[str], str]] = []
        self.sid = str(uuid.uuid4())

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> RunResult:
        self.calls.append((argv, cwd))
        short = self.sid[:8]
        job(self.root, short, self.sid, resumeSessionId=self.sid, cwd=cwd)
        register(
            self.root,
            sessionId=self.sid,
            kind="bg",
            jobId=short,
            status="idle",
            statusUpdatedAt=1000,
        )
        return RunResult(0, f"backgrounded · {short} (idle — send a prompt to start)")


class Rm:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> tuple[int, str]:
        self.calls.append(argv)
        return 0, ""


def new_actions(
    ctx: Context,
    fake: FakeClaude,
    term: Terminal,
    cwd: Path,
    remotes: Mapping[str, Remote] | None = None,
) -> tuple[Actions, NewBg, Rm]:
    bg, rm = NewBg(fake.root), Rm()
    a = actions(ctx, fake, term, cwd)
    launcher_of(a).run_claude = bg
    launcher_of(a).run_rm = rm
    a.remotes = lambda: remotes or {}
    return a, bg, rm


@needs_proc
def test_a_new_session_starts_with_no_prompt_and_attaches(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    term = Terminal()
    a, bg, rm = new_actions(ctx, fake, term, tmp_path)

    def attach_and_type(argv: list[str], cwd: str) -> int:
        term.attached.append((argv, cwd))
        conversation(fake, bg.sid)
        return 0

    a.run = attach_and_type
    assert a.new(list, ctx.host, str(workspace)) == (None, bg.sid)
    assert bg.calls[0][0][-1] == "--bg" and "--" not in bg.calls[0][0]
    assert bg.calls[0][1] == str(workspace)
    assert term.attached == [(["claude", "attach", bg.sid[:8]], str(workspace))]
    # The session got a message: the job stays, and its record goes.
    assert rm.calls == []
    assert ctx.state.items("new_job:") == []


@needs_proc
def test_a_new_session_with_no_message_loses_its_job(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    term = Terminal()
    a, bg, rm = new_actions(ctx, fake, term, tmp_path)
    assert a.new(list, ctx.host, str(tmp_path)) == (None, None)
    assert rm.calls == [["claude", "rm", bg.sid[:8]]]
    assert ctx.state.items("new_job:") == []
    assert any("no message" in line for line in term.said)


@needs_proc
def test_a_new_job_that_continues_a_different_session_stays(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    term = Terminal()
    a, bg, rm = new_actions(ctx, fake, term, tmp_path)
    other = str(uuid.uuid4())

    def attach_and_resume(argv: list[str], cwd: str) -> int:
        job(fake.root, bg.sid[:8], bg.sid, resumeSessionId=other, cwd=cwd)
        return 0

    a.run = attach_and_resume
    assert a.new(list, ctx.host, str(tmp_path)) == (None, bg.sid)
    assert rm.calls == []
    assert ctx.state.items("new_job:") == []


@needs_proc
def test_the_launcher_removes_an_old_empty_new_job(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    term = Terminal()
    a, bg, rm = new_actions(ctx, fake, term, tmp_path)
    launcher = launcher_of(a)
    now = [10_000.0]
    launcher.wall = lambda: now[0]
    result = launcher.start_idle(str(tmp_path))
    assert result.session == bg.sid
    launcher.drop_empty_jobs()
    assert rm.calls == []
    now[0] += 600
    launcher.drop_empty_jobs()
    assert rm.calls == [["claude", "rm", bg.sid[:8]]]
    assert ctx.state.items("new_job:") == []


@needs_proc
def test_a_new_session_follows_the_launcher_rules(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    term = Terminal()
    a, bg, _ = new_actions(ctx, fake, term, tmp_path)
    launcher_of(a).launches = False
    message, sid = a.new(list, ctx.host, str(tmp_path))
    assert sid is None and message is not None and "launches are off" in message
    assert bg.calls == []


def test_the_workspaces_are_the_cwd_then_the_leases_of_the_host(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    old, new, gone = tmp_path / "old", tmp_path / "new", tmp_path / "gone"
    old.mkdir()
    new.mkdir()

    def held(host: str, workspace: Path, last: str) -> Row:
        s = summary({"state": "held", "host": host, "workspace": str(workspace)})
        s["state"]["last_append"] = last
        return rows([s], {}, set(), "laptop")[0]

    found = [
        held("laptop", old, "2026-12-01T10:00:00Z"),
        held("laptop", new, "2026-12-02T10:00:00Z"),
        held("laptop", gone, "2026-12-03T10:00:00Z"),
        held("laptop", tmp_path, "2026-12-03T10:00:00Z"),
        held("agent-1", Path("/srv/far"), "2026-12-01T10:00:00Z"),
    ]
    a = actions(ctx, fake, Terminal(), tmp_path)
    assert a.workspaces(found, "laptop") == [str(tmp_path), str(new), str(old)]
    assert a.workspaces(found, "agent-1") == ["/srv/far"]


def test_a_new_session_on_another_host_runs_the_remote_command(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    s = summary({"state": "held", "host": "agent-1", "workspace": "/srv/far"})
    found = rows([s], {}, set(), "laptop", {"agent-1": LAPTOP2})
    # The host that matches "agent", the first workspace, then the
    # confirmation of the way.
    term = Terminal("y", picks=["agent\n", "\n"])
    a, bg, _ = new_actions(ctx, fake, term, tmp_path, {"agent-1": LAPTOP2})
    assert a.new(lambda: found) == (None, None)
    command = [
        "ssh",
        "-t",
        "-o",
        "ConnectTimeout=10",
        "--",
        "agent-1.example.ts.net",
        (
            'exec "${SHELL:-/bin/sh}" -l -c '
            "'/opt/hs/bin/hyperspace attach --no-remote --new "
            "--workspace=/srv/far'"
        ),
    ]
    assert term.attached == [(command, str(tmp_path))]
    assert bg.calls == []


def test_a_new_session_types_a_path_on_another_host(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    # A path that starts with ~ is not absolute on the other host.
    term = Terminal("y", picks=["ag\n", "~far\n\x15/srv/other dir/\n"])
    a, _, _ = new_actions(ctx, fake, term, tmp_path, {"agent-1": LAPTOP2})
    assert a.new(list) == (None, None)
    assert "not an absolute path of a directory on agent-1" in term.said
    assert term.attached[0][0][-1].endswith("'--workspace=/srv/other dir'\"'\"''")


def test_a_failed_remote_start_names_an_old_client(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    term = Terminal("y")
    a, _, _ = new_actions(ctx, fake, term, tmp_path, {"agent-1": LAPTOP2})
    a.run = lambda argv, cwd: 2
    message, _ = a.new(list, "agent-1", "/srv/far")
    assert message is not None and "too old" in message


def test_with_no_other_host_a_new_session_does_not_ask_for_the_host(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    # Only the workspace question: the user goes back.
    term = Terminal(picks=["\x1b"])
    a, bg, _ = new_actions(ctx, fake, term, tmp_path)
    assert a.new(list) == ("cancelled", None)
    assert not any("host of the new session" in line for line in term.said)
    assert bg.calls == []


@pytest.mark.usefixtures("no_terminal")
def test_n_starts_a_new_session_and_selects_it() -> None:
    found = rows(
        [summary({"state": "held", "host": "laptop"}, title=t) for t in ("a", "b")],
        {},
        set(),
        "laptop",
    )
    recorder = Recorder()
    p = picker(found, recorder)
    shown = attach.ordered(found, p.cells)
    recorder.new_sid = shown[1].session_id
    assert p._main(Screen(ord("n"), ord("q"))) == 0  # pyright: ignore[reportPrivateUsage]
    assert recorder.done == ["new"]
    assert p.selected == shown[1].session_id


# --- Trust -------------------------------------------------------------------------


def test_an_untrusted_workspace_runs_claude_again_on_the_terminal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runs: list[str] = []

    def first(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None
    ) -> RunResult:
        runs.append("bg")
        return RunResult(1, "Workspace not trusted. Run `claude` in /ws once")

    def second(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> tuple[int | None, str]:
        runs.append("terminal")
        return 0, "\x1b[2J trust? \r\nbackgrounded · \x1b[36mabc\x1b[0m (idle)\r\n"

    monkeypatch.setattr(launcher_mod, "run_bg", first)
    monkeypatch.setattr(attach, "run_on_terminal", second)
    monkeypatch.setattr(attach, "on_terminal", lambda: True)
    result = launcher_mod.run_bg_trusting(["claude", "--bg"], "/ws", 10.0, {})
    assert runs == ["bg", "terminal"]
    assert result.returncode == 0
    assert "backgrounded · abc (idle)\n" in result.output
    assert "does not trust /ws" in capsys.readouterr().out

    # "No, exit" in the dialog: the reason is not a line of the dialog.
    def refused(
        argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> tuple[int | None, str]:
        return 1, "\x1b[1m Accessing workspace:\r\n ❯ No, exit\r\n"

    monkeypatch.setattr(attach, "run_on_terminal", refused)
    result = launcher_mod.run_bg_trusting(["claude", "--bg"], "/ws", 10.0, {})
    assert result.returncode == 1
    assert result.output == "no job after the trust dialog of Claude Code (status 1)"

    # With no terminal, the first result stays.
    runs.clear()
    monkeypatch.setattr(attach, "on_terminal", lambda: False)
    result = launcher_mod.run_bg_trusting(["claude", "--bg"], "/ws", 10.0, {})
    assert runs == ["bg"] and result.returncode == 1


def test_run_on_terminal_gives_input_to_the_process_and_keeps_its_output(
    tmp_path: Path,
) -> None:
    master, slave = pty.openpty()
    # Input before the start is flushed, so that a key that the user pressed
    # earlier does not answer the trust dialog.
    os.write(master, b"early\r")
    # A process, not a thread: a fork with threads can deadlock.
    typing = subprocess.Popen(["sh", "-c", "sleep 0.5; printf 'yes\\r'"], stdout=master)
    try:
        script = 'read -r a; printf "got %s\\n" "$a"; echo "backgrounded · abc"'
        code, output = attach.run_on_terminal(
            ["sh", "-c", script],
            str(tmp_path),
            10.0,
            dict(os.environ),
            stdin=slave,
            stdout=slave,
        )
    finally:
        typing.wait()
        os.close(master)
        os.close(slave)
    assert code == 0
    assert "got yes" in output
    assert "backgrounded · abc" in output


@needs_proc
def test_a_failed_attach_of_a_new_session_shows_the_failure(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    a, bg, rm = new_actions(ctx, fake, Terminal(), tmp_path)
    a.run = lambda argv, cwd: 1
    message, sid = a.new(list, ctx.host, str(tmp_path))
    assert sid is None
    assert (
        message
        == f"claude attach {bg.sid[:8]} exited with status 1; the job is removed"
    )
    assert rm.calls == [["claude", "rm", bg.sid[:8]]]


# --- Ctrl+Z ------------------------------------------------------------------------

# Runs `run_attach` with the pseudo-terminal on fd 0 as its controlling
# terminal, and prints the result.
RUN_ATTACH = """
import fcntl, os, sys, termios
from hyperspace_client import attach
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
try:
    result = f"exit {attach.run_attach(sys.argv[1:], '.')}"
except attach.Suspended:
    result = "suspended"
print(f"result: {result}, foreground: {os.tcgetpgrp(0) == os.getpgrp()}")
"""


def run_attach_on_terminal(command: str, keys: bytes, cwd: Path) -> str:
    """Run `sh -c command` through `run_attach` on a pseudo-terminal. Type
    `keys` when the command prints `ready`. Return the output."""
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [sys.executable, "-c", RUN_ATTACH, "sh", "-c", command],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=cwd,
        start_new_session=True,
    )
    os.close(slave)
    out = b""
    typed = False
    deadline = time.monotonic() + 20
    try:
        while b"result:" not in out and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    out += os.read(master, 4096)
                except OSError:
                    break
            if not typed and b"ready" in out:
                os.write(master, keys)
                typed = True
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(master)
    return out.decode(errors="replace").replace("\r", "")


def test_run_attach_gives_the_terminal_to_the_command(tmp_path: Path) -> None:
    # A command that reads the terminal stops (SIGTTIN) if it does not have it.
    out = run_attach_on_terminal("echo ready; read -r x; exit 3", b"go\r", tmp_path)
    assert "result: exit 3, foreground: True" in out


def test_ctrl_c_goes_only_to_the_command(tmp_path: Path) -> None:
    out = run_attach_on_terminal("echo ready; exec sleep 30", b"\x03", tmp_path)
    assert f"result: exit {-signal.SIGINT}, foreground: True" in out


def test_ctrl_z_before_claude_code_has_the_terminal_stops_the_attach(
    tmp_path: Path,
) -> None:
    command = "echo $$ > pid; echo ready; exec sleep 30"
    out = run_attach_on_terminal(command, b"\x1a", tmp_path)
    assert "result: suspended, foreground: True" in out
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


@needs_proc
def test_ctrl_z_before_the_attach_of_a_new_session_removes_its_job(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    a, bg, rm = new_actions(ctx, fake, Terminal(), tmp_path)

    def suspended(argv: list[str], cwd: str) -> int:
        raise attach.Suspended

    a.run = suspended
    assert a.new(list, ctx.host, str(tmp_path)) == ("cancelled", None)
    assert rm.calls == [["claude", "rm", bg.sid[:8]]]


@pytest.mark.usefixtures("no_terminal")
def test_ctrl_z_in_an_action_cancels_it_and_shows_the_list() -> None:
    found = rows([summary({"state": "held", "host": "laptop"})], {}, set(), "laptop")
    p = picker(found, Recorder())

    def suspend(sid: str) -> str:
        assert p.outside
        p.on_suspend(signal.SIGTSTP, None)
        return sid

    p.tail = suspend
    assert p._main(Screen(ord("t"), ord("q"))) == 0  # pyright: ignore[reportPrivateUsage]
    assert p.status == "cancelled"
    assert not p.outside


@pytest.mark.usefixtures("no_terminal")
def test_the_filter_continues_after_a_signal() -> None:
    p = picker([], Recorder())
    screen = Screen(ord("/"), curses.error("no input"), "a", "\n", ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    assert p.text == "a"


# --- The harness of a new session --------------------------------------------------

BOTH = ("claude-code", "agy")
AGENT_AGY = Remote(LAPTOP2.ways, LAPTOP2.client, harnesses=BOTH)


def test_a_host_with_only_claude_code_asks_no_harness(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    # The host, then the workspace. There is no harness question.
    term = Terminal("y", picks=["agent\n", "/srv/far\n"])
    a, _, _ = new_actions(ctx, fake, term, tmp_path, {"agent-1": LAPTOP2})
    a.harnesses = BOTH
    assert a.new(list) == (None, None)
    assert "harness of the new session" not in term.said
    assert "--harness" not in term.attached[0][0][-1]


def test_a_new_session_on_another_host_can_be_an_agy_session(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    # The host, the harness (Down to agy), the workspace, the confirmation.
    term = Terminal("y", picks=["agent\n", "\x0e\n", "/srv/far\n"])
    a, bg, _ = new_actions(ctx, fake, term, tmp_path, {"agent-1": AGENT_AGY})
    assert a.new(list) == (None, None)
    assert "harness of the new session" in term.said
    assert term.attached[0][0][-1].endswith(
        "'/opt/hs/bin/hyperspace attach --no-remote --new --harness=agy "
        "--workspace=/srv/far'"
    )
    assert any("Starting an agy session in /srv/far on agent-1" in s for s in term.said)
    assert ctx.state.get(attach.LAST_HARNESS) == "agy"
    assert bg.calls == []


def test_a_host_that_sends_harnesses_gets_the_harness_of_claude_code(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    # A client that sends its harnesses knows `--harness`: give it, so that
    # it does not ask again on that host.
    term = Terminal("y", picks=["\n"])
    a, _, _ = new_actions(ctx, fake, term, tmp_path, {"agent-1": AGENT_AGY})
    assert a.new(list, "agent-1", "/srv/far") == (None, None)
    assert term.attached[0][0][-1].endswith(
        "--new --harness=claude-code --workspace=/srv/far'"
    )


def test_the_harness_option_selects_the_hosts(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    remotes = {"agent-1": AGENT_AGY, "agent-2": LAPTOP2}
    # Only agent-1 can start agy: there is no host question, and no harness
    # question.
    term = Terminal("y", picks=["/srv/far\n"])
    a, _, _ = new_actions(ctx, fake, term, tmp_path, remotes)
    assert a.new(list, harness="agy") == (None, None)
    assert term.said[0] == "workspace on agent-1"
    assert "--harness=agy" in term.attached[0][0][-1]
    assert ctx.state.get(attach.LAST_HARNESS) == "agy"
    # A host that cannot start the harness.
    a.run = term.run
    message, _ = a.new(list, "agent-2", "/srv/far", "agy")
    assert message == "agent-2 cannot start agy sessions"
    message, _ = a.new(list, ctx.host, str(tmp_path), "agy")
    assert message == "laptop cannot start agy sessions"
    a.no_remote = True
    message, _ = a.new(list, harness="agy")
    assert message == "no host can start agy sessions"


def test_the_harness_question_puts_the_last_choice_first(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    asked: list[list[str]] = []
    term = Terminal(picks=["\x1b"])
    a, _, _ = new_actions(ctx, fake, term, tmp_path)
    a.harnesses = BOTH

    def choose(question: Question) -> str | None:
        asked.append([c.value for c in question.choices])
        return term.choose(question)

    a.choose = choose
    assert a.new(list) == ("cancelled", None)
    ctx.state.put(attach.LAST_HARNESS, "agy")
    term.picks = ["\x1b"]
    assert a.new(list) == ("cancelled", None)
    assert asked == [list(BOTH), ["agy", "claude-code"]]


def test_without_the_agy_driver_a_new_agy_session_fails(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    term = Terminal()
    a, bg, _ = new_actions(ctx, fake, term, tmp_path)
    a.harnesses = BOTH
    message, _ = a.new(list, ctx.host, str(tmp_path), "agy")
    assert message == "this host cannot run agy sessions (agy or tmux)"
    assert bg.calls == []


def test_the_harnesses_of_this_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = {"claude": "/bin/claude"}
    monkeypatch.setattr(cli.shutil, "which", found.get)
    agy: list[str | None] = [None]
    monkeypatch.setattr(agy_driver, "unavailable", lambda _: agy[0])
    cfg = Config(host="laptop", state_dir=tmp_path)
    assert cli.new_harnesses(cfg) == ["claude-code", "agy"]
    cfg.harnesses = ["claude-code"]
    assert cli.new_harnesses(cfg) == ["claude-code"]
    cfg.harnesses = None
    agy[0] = "no tmux"
    found.clear()
    assert cli.new_harnesses(cfg) == []


def test_the_harness_needs_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HYPERSPACE_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("HYPERSPACE_URL", "http://127.0.0.1")
    monkeypatch.setenv("HYPERSPACE_TOKEN", "token")
    monkeypatch.setenv("HYPERSPACE_HOST", "laptop")
    assert cli.main(["attach", "--harness", "agy"]) == 1
    assert "need --new" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc:
        cli.main(["attach", "--new", "--harness", "other"])
    assert exc.value.code == 2


def test_the_host_record_has_the_harnesses(ctx: Context) -> None:
    register_host(ctx, force=True, harnesses=BOTH)
    [record] = [h for h in ctx.api.hosts() if h["name"] == "laptop"]
    assert record.get("harnesses") == list(BOTH)


@needs_proc
def test_a_new_session_gets_the_project_that_the_user_selects(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    term = Terminal()
    a, bg, _ = new_actions(ctx, fake, term, tmp_path)

    key = f"launch_project:claude-code:{bg.sid}"
    during: list[str | None] = []

    def attach_and_type(argv: list[str], cwd: str) -> int:
        # The project is saved before the attach: the sync of the first
        # upload writes it while the user is attached.
        during.append(ctx.state.get(key))
        conversation(fake, bg.sid)
        return 0

    asked: list[Question] = []

    def pick(question: Question) -> str:
        asked.append(question)
        return question.choices[1].value

    a.run = attach_and_type
    a.choose = pick
    choices = [attach.Choice("p1", "a project"), attach.Choice("p2", "a task")]
    assert a.new(list, ctx.host, str(workspace), project_choices=choices) == (
        None,
        bg.sid,
    )
    assert [q.title for q in asked] == ["project of the new session"]
    [saved] = during
    assert saved is not None and json.loads(saved)["project"] == "p2"
    assert ctx.state.get(key) == saved


@needs_proc
def test_a_new_session_keeps_its_project_after_a_failed_attach(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    a, bg, rm = new_actions(ctx, fake, Terminal(), tmp_path)

    def attach_type_and_fail(argv: list[str], cwd: str) -> int:
        conversation(fake, bg.sid)
        return 1

    a.run = attach_type_and_fail
    message, _ = a.new(list, ctx.host, str(tmp_path), project="p1")
    assert message == f"claude attach {bg.sid[:8]} exited with status 1"
    assert rm.calls == []
    saved = ctx.state.get(f"launch_project:claude-code:{bg.sid}")
    assert saved is not None and json.loads(saved)["project"] == "p1"


@needs_proc
def test_a_new_session_keeps_its_project_after_ctrl_c(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    a, bg, rm = new_actions(ctx, fake, Terminal(), tmp_path)

    def attach_type_and_interrupt(argv: list[str], cwd: str) -> int:
        conversation(fake, bg.sid)
        raise KeyboardInterrupt

    a.run = attach_type_and_interrupt
    assert a.new(list, ctx.host, str(tmp_path), project="p1") == ("cancelled", None)
    assert rm.calls == []
    saved = ctx.state.get(f"launch_project:claude-code:{bg.sid}")
    assert saved is not None and json.loads(saved)["project"] == "p1"


@needs_proc
def test_a_new_session_with_no_message_leaves_no_project(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    a, bg, rm = new_actions(ctx, fake, Terminal(), tmp_path)
    assert a.new(list, ctx.host, str(tmp_path), project="p1") == (None, None)
    assert rm.calls == [["claude", "rm", bg.sid[:8]]]
    assert ctx.state.items("launch_project:") == []
    # Also when the attach fails, and when the user presses Ctrl+C.
    a.run = lambda argv, cwd: 1
    message, _ = a.new(list, ctx.host, str(tmp_path), project="p1")
    assert message is not None and message.endswith("; the job is removed")
    assert ctx.state.items("launch_project:") == []

    def interrupt(argv: list[str], cwd: str) -> int:
        raise KeyboardInterrupt

    a.run = interrupt
    assert a.new(list, ctx.host, str(tmp_path), project="p1") == ("cancelled", None)
    assert len(rm.calls) == 3
    assert ctx.state.items("launch_project:") == []


@needs_proc
def test_the_launcher_removes_the_project_with_an_old_empty_new_job(
    ctx: Context, fake: FakeClaude, tmp_path: Path
) -> None:
    a, bg, rm = new_actions(ctx, fake, Terminal(), tmp_path)
    launcher_of(a).wall = lambda: 10_000.0
    result = launcher_of(a).start_idle(str(tmp_path))
    assert result.session == bg.sid
    projects.save_project(ctx.state, "claude-code", bg.sid, "p1", "user", None)
    launcher_of(a).wall = lambda: 10_600.0
    launcher_of(a).drop_empty_jobs()
    assert rm.calls == [["claude", "rm", bg.sid[:8]]]
    assert ctx.state.items("launch_project:") == []


def test_the_command_of_a_new_session_can_name_the_project() -> None:
    way = Way(SSH, dest="laptop")
    command = reach.new_argv(way, "hyperspace", "/srv/a", None, project="p1")
    assert command[-1].endswith("--workspace=/srv/a --project=p1'")
    with pytest.raises(ValueError):
        reach.new_argv(way, "hyperspace", "/srv/a", None, project="a b")


def test_new_command_opens_a_fresh_prompt_and_saves_drafts(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from hyperspace_client.prompt import Drafts

    cfg = Config(
        url="http://localhost",
        token="unused",
        host="laptop",
        state_dir=tmp_path / "state",
    )
    monkeypatch.setattr(cli, "Api", lambda *_: server.api("laptop"))
    monkeypatch.setattr(attach, "on_terminal", lambda: True)
    monkeypatch.setattr(cli, "new_harnesses", lambda _: [H])
    for text in ("one", "two"):
        with (
            create_pipe_input() as inp,
            create_app_session(input=inp, output=DummyOutput()),
        ):
            inp.send_text(text + "\x07")
            args = cli.build_parser().parse_args(
                ["attach", "--new", "--workspace", str(tmp_path)]
            )
            assert cli.cmd_attach(args, cfg) == 0
    state = State(cfg.state_dir)
    try:
        drafts = Drafts(state, server.api("laptop").cache_identity).recent()
        assert [d.text for d in drafts] == ["two", "one"]
        assert all(d.workspace == str(tmp_path) for d in drafts)
    finally:
        state.close()


def test_remote_prompt_needs_confirmation_and_acknowledgement(
    ctx: Context, fake: FakeClaude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from hyperspace_client.prompt import Drafts
    from hyperspace_client.prompt_wire import Sender

    term = Terminal("n", "y")
    a, _, _ = new_actions(ctx, fake, term, tmp_path, {"agent-1": AGENT_AGY})
    drafts = Drafts(ctx.state, ctx.api.cache_identity)
    seen: list[str] = []

    def remote(argv: list[str], *_: object, sender: Sender) -> tuple[int, str]:
        assert "--read-prompt" in argv[-1] and "--model=opus" in argv[-1]
        assert "private" not in argv[-1] and all("private" not in s for s in term.said)
        seen.append(sender.text)
        if len(seen) == 1:
            return 2, ""
        sender.started()
        sender.accepted = True
        return 0, ""

    monkeypatch.setattr(attach, "run_on_terminal", remote)

    def enter(keys: str) -> str | None:
        with (
            create_pipe_input() as inp,
            create_app_session(input=inp, output=DummyOutput()),
        ):
            inp.send_text(keys + "\x03")
            return a.compose(list)[0]

    assert enter("@agent-1 @/srv/work @opus private\r") == "cancelled"
    assert not seen and len(drafts.recent()) == 1
    assert "Draft kept" in (enter("\x12\x0e\r\r") or "")
    assert len(drafts.recent()) == 1
    assert enter("\x12\x0e\r\r") is None
    assert not drafts.recent() and seen == ["private", "private"]
