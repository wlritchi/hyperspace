# vim: filetype=python
"""Mark done and move from the attach list (see the attach done and move
spec): the writes of the actions on a server, the delay and the undo of a
mark, and the pick-up of a session in the tree of projects."""

from __future__ import annotations

import curses
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from _hs import FakeClaude, Server, context, make_server, prompt, text_reply
from hyperspace_client import attach
from hyperspace_client.attach import Actions, Picker, Row, rows
from hyperspace_client.cli import status_row
from hyperspace_client.state import State
from hyperspace_client.sync import Context, Syncer
from hyperspace_protocol import ROOT, SessionSummary, StatusEvent
from test_e2e_attach import Screen, run_now
from test_e2e_attach_tree import session

HARNESS = "claude-code"
WS = "/home/user/project"


# --- The writes of the actions -----------------------------------------------------


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    s = make_server(tmp_path / "server")
    yield s
    s.close()


@pytest.fixture
def ctx(server: Server, tmp_path: Path) -> Iterator[Context]:
    fake = FakeClaude(tmp_path / "claude")
    c = context(server.api("laptop"), tmp_path / "state", fake, "laptop")
    c.fake = fake  # type: ignore[attr-defined]
    yield c
    c.state.close()


def synced(ctx: Context, title: str, **links: str) -> str:
    fake: FakeClaude = ctx.fake  # type: ignore[attr-defined]
    path = fake.transcript(WS)
    fake.write(path, prompt(title), text_reply())
    found = ctx.adapter.session_for_transcript(path)
    assert found is not None
    record = ctx.state.session(HARNESS, found.session_id)
    record.metadata["title"] = title
    if links:
        record.metadata["links"] = links
    ctx.state.save_session(record, ("metadata",))
    Syncer(ctx, found, WS).run()
    return found.session_id


def row_of(ctx: Context, sid: str) -> Row:
    found = [
        s
        for s in ctx.api.all_sessions(None, open="1")
        if s["session_id"] == sid  # pyright: ignore[reportTypedDictNotRequiredAccess]
    ]
    [summary] = cast(list[SessionSummary], found)
    [row] = rows([summary], {}, "laptop")
    return row


def test_mark_done_and_reopen_write_the_status(ctx: Context) -> None:
    sid = synced(ctx, "a task")
    actions = Actions(ctx, {}, "/", say=lambda _: None)
    row = row_of(ctx, sid)
    done = actions.mark_done(row)
    assert not isinstance(done, str)
    assert (done["status"], done["source"]["kind"], done["explicit"]) == (
        "done",
        "user",
        True,
    )
    again = actions.reopen(row, done)
    assert not isinstance(again, str)
    assert (again["status"], again.get("reason")) == ("ready", "idle")
    # The base of the reopen is the mark: it does not replace a status that
    # came after the mark.
    later = actions.mark_done(row)
    assert not isinstance(later, str)
    status = ctx.api.state(HARNESS, sid)["status"]  # pyright: ignore[reportTypedDictNotRequiredAccess]
    assert status["seq"] == later["seq"]
    newer = ctx.api.add_status(
        HARNESS,
        sid,
        {
            "status": "working",
            "source_kind": "user",
            "explicit": True,
            "base_seq": status["seq"],
        },  # type: ignore[arg-type]
    )
    message = actions.reopen(row, later)
    assert message == f"{sid[:8]}: not reopened: the status changed after the mark"
    status = ctx.api.state(HARNESS, sid)["status"]  # pyright: ignore[reportTypedDictNotRequiredAccess]
    assert status["seq"] == newer["seq"]


def test_move_writes_the_project(ctx: Context) -> None:
    project = synced(ctx, "the project")
    sid = synced(ctx, "a task")
    actions = Actions(ctx, {}, "/", say=lambda _: None)
    row = row_of(ctx, sid)
    assert actions.move(row, project) is None
    state = ctx.api.state(HARNESS, sid)
    assert state["project"]["project"] == project  # pyright: ignore[reportTypedDictNotRequiredAccess]
    assert state["project"]["event"]["source"]["kind"] == "user"  # pyright: ignore[reportTypedDictNotRequiredAccess]
    # A move under a session that is under this session makes a cycle.
    message = actions.move(row_of(ctx, project), sid)
    assert message is not None
    assert message.startswith(f"{project[:8]}: not moved: ")
    assert actions.move(row, ROOT) is None
    assert ctx.api.state(HARNESS, sid)["project"]["project"] == ROOT  # pyright: ignore[reportTypedDictNotRequiredAccess]


# --- The keys ------------------------------------------------------------------------


@pytest.fixture
def no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("curs_set", "set_escdelay", "endwin"):
        monkeypatch.setattr(curses, name, lambda *_: None)


@pytest.fixture
def state(tmp_path: Path) -> Iterator[State]:
    s = State(tmp_path / "state")
    yield s
    s.close()


class FakeServer:
    """The actions of the list, on the summaries of a fake server."""

    def __init__(self, sessions: list[SessionSummary], state: State) -> None:
        self.ctx = SimpleNamespace(state=state, host="laptop")
        self.sessions = {s["session_id"]: s for s in sessions}
        self.calls: list[tuple[str, str, str]] = []
        self.refuse: str | None = None
        self.seq = 10

    def summaries(self) -> list[SessionSummary]:
        return list(self.sessions.values())

    def _event(self, status: str, reason: str | None = None) -> StatusEvent:
        self.seq += 1
        event: dict[str, Any] = {
            "seq": self.seq,
            "status": status,
            "explicit": True,
            "source": {"kind": "user", "host": "laptop"},
        }
        if reason is not None:
            event["reason"] = reason
        return cast(StatusEvent, event)

    def _set(self, sid: str, **changes: Any) -> None:
        s = self.sessions[sid]
        self.sessions[sid] = cast(
            SessionSummary, {**s, "state": {**s["state"], **changes}}
        )

    def mark_done(self, row: Row) -> StatusEvent | str:
        self.calls.append(("done", row.session_id, ""))
        if self.refuse is not None:
            return self.refuse
        event = self._event("done")
        self._set(row.session_id, status=event)
        return event

    def reopen(self, row: Row, done: StatusEvent) -> StatusEvent | str:
        self.calls.append(("reopen", row.session_id, str(done["seq"])))
        event = self._event("ready", "idle")
        self._set(row.session_id, status=event)
        return event

    def move(self, row: Row, project: str) -> str | None:
        self.calls.append(("move", row.session_id, project))
        if self.refuse is not None:
            return self.refuse
        under = None
        if project != ROOT:
            target = self.sessions[project]
            under = {
                "harness": HARNESS,
                "session_id": project,
                "title": target["metadata"]["title"],  # pyright: ignore[reportTypedDictNotRequiredAccess]
            }
        else:
            root = next(
                (
                    s
                    for s in self.sessions.values()
                    if s["state"].get("project", {}).get("root")
                ),
                None,
            )
            if root is not None:
                under = {"harness": HARNESS, "session_id": root["session_id"]}
        self._set(
            row.session_id,
            project={"project": project, "rule": "event", "seq": 1},
            shown_under=under,
        )
        return None

    def message(self, row: Row) -> str | None:
        return None

    def do(self, row: Row, action: Callable[[Row], str | None] | None = None) -> str:
        self.calls.append(("attach", row.session_id, ""))
        return "attached"


def picker(
    server: FakeServer, tree_mode: bool = True, clock: list[float] | None = None
) -> Picker:
    now = clock if clock is not None else [0.0]
    p = Picker(
        lambda: rows(server.summaries(), {}, "laptop"),
        server,  # pyright: ignore[reportArgumentType]
        lambda s: status_row(s, 1_800_000_000.0, 1e12),
        lambda sid: sid,
        tree_mode=tree_mode,
        run_load=run_now,
        clock=lambda: now[0],
    )
    p.refresh()
    return p


def tree() -> dict[str, SessionSummary]:
    root = session("root work", root=True)
    p = session("a project", under=root, last=1)
    t1 = session("task one", status="ready", reason="asked", under=p, last=2)
    t2 = session("task two", under=p, last=3)
    other = session("other project", status="ready", reason="idle", last=4)
    alone = session("alone", status="ready", reason="idle", last=5)
    return {"root": root, "p": p, "t1": t1, "t2": t2, "other": other, "alone": alone}


def titles(p: Picker) -> list[str]:
    return [r.title for r in p.visible()]


def lines(screen: Screen) -> list[str]:
    return [screen.lines[y] for y in sorted(screen.lines)]


@pytest.mark.usefixtures("no_terminal")
def test_d_marks_done_after_the_delay(state: State) -> None:
    s = tree()
    server = FakeServer(list(s.values()), state)
    now = [0.0]
    p = picker(server, clock=now)
    sid = s["alone"]["session_id"]
    p.selected = sid
    screen = Screen(ord("d"), ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    # The mark waits: nothing is written, and the row shows the countdown.
    assert server.calls == []
    text = lines(screen)
    row = next(x for x in text if "alone" in x)
    assert "done in 5s" in row
    assert f"{sid[:8]} is done in 5s · u undo" in text[-2]
    # When the delay ends, the list writes the mark.
    now[0] = attach.DONE_DELAY
    assert p._main(Screen(ord("q"))) == 0  # pyright: ignore[reportPrivateUsage]
    assert server.calls == [("done", sid, "")]
    assert attach.recently_done(next(r for r in p.found if r.session_id == sid).summary)
    # `d` on a done row writes nothing.
    p.selected = sid
    p._mark(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert p.status == f"{sid[:8]} is done already"
    # `u` reopens it, with the mark as the base.
    p._undo()  # pyright: ignore[reportPrivateUsage]
    assert server.calls[-1] == ("reopen", sid, str(server.seq - 1))
    assert p.status == f"{sid[:8]} is open again"
    assert "alone" in titles(p)


@pytest.mark.usefixtures("no_terminal")
def test_u_in_the_delay_writes_nothing(state: State) -> None:
    s = tree()
    server = FakeServer(list(s.values()), state)
    now = [0.0]
    p = picker(server, clock=now)
    p.selected = s["alone"]["session_id"]
    assert p._main(Screen(ord("d"), ord("u"), ord("q"))) == 0  # pyright: ignore[reportPrivateUsage]
    now[0] = 60.0
    assert p._main(Screen(ord("q"))) == 0  # pyright: ignore[reportPrivateUsage]
    assert server.calls == []
    assert p.status == f"{s['alone']['session_id'][:8]} stays open: the mark is undone"
    p._undo()  # pyright: ignore[reportPrivateUsage]
    assert p.status == "nothing to undo"


@pytest.mark.usefixtures("no_terminal")
def test_an_action_that_leaves_the_list_writes_the_marks_first(state: State) -> None:
    s = tree()
    server = FakeServer(list(s.values()), state)
    p = picker(server)
    alone, other = s["alone"]["session_id"], s["other"]["session_id"]
    p.selected = alone
    screen = Screen(ord("d"), curses.KEY_DOWN, 10, ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    assert server.calls == [("done", alone, ""), ("attach", other, "")]
    # A failed write shows its error, and the action does not run.
    server.calls = []
    server.refuse = "refused"
    p.selected = other
    assert p._main(Screen(ord("d"), 10, ord("q"))) == 0  # pyright: ignore[reportPrivateUsage]
    assert server.calls == [("done", other, "")]
    assert p.status == "refused"


@pytest.mark.usefixtures("no_terminal")
def test_the_end_of_the_command_writes_the_marks(
    state: State,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    s = tree()
    server = FakeServer(list(s.values()), state)
    p = picker(server)
    p.selected = s["alone"]["session_id"]
    monkeypatch.setattr(
        curses, "wrapper", lambda main: main(Screen(ord("d"), ord("q")))
    )
    assert p.run() == 0
    assert server.calls == [("done", s["alone"]["session_id"], "")]
    # A write that fails prints its error, and the exit status is 1.
    server.refuse = "refused"
    p.selected = s["other"]["session_id"]
    assert p.run() == 1
    assert "refused" in capsys.readouterr().err


@pytest.mark.usefixtures("no_terminal")
def test_m_picks_up_and_enter_moves(state: State) -> None:
    s = tree()
    server = FakeServer(list(s.values()), state)
    p = picker(server)
    alone, other = s["alone"]["session_id"], s["other"]["session_id"]
    assert titles(p) == ["root work", "a project", "alone", "other project"]
    p.selected = alone
    # The first target is the row of its project: the root row. Down: "a
    # project", which is collapsed. The session is the only row under it.
    screen = Screen(ord("m"), -1, curses.KEY_DOWN, -1)
    with pytest.raises(IndexError):
        p._main(screen)  # pyright: ignore[reportPrivateUsage]
    assert p.picked == alone
    assert p.selected == s["p"]["session_id"]
    assert titles(p) == ["root work", "a project", "alone", "other project"]
    assert p.depth[alone] == 1
    line = next(x for x in screen.lines.values() if "alone" in x)
    assert line.startswith("» ")
    assert "  alone" in line
    assert "moving alone: enter puts it under a project" in lines(screen)[-2]
    assert attach.PICK_FOOTER in lines(screen)[-1]
    # → expands the target: the session is at its place among the sessions
    # under it.
    p._pick_key(Screen(), curses.KEY_RIGHT, p.visible(), p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert titles(p) == [
        "root work",
        "a project",
        "task one",
        "task two",
        "alone",
        "other project",
    ]
    # Enter moves it, and the cursor is on the moved session.
    assert p._main(Screen(10, ord("q"))) == 0  # pyright: ignore[reportPrivateUsage]
    assert server.calls == [("move", alone, s["p"]["session_id"])]
    assert p.picked is None
    assert p.selected == alone
    assert p.status == f"{alone[:8]} moved under a project · u undo"
    # `u` moves it back to its stored project from before.
    p._undo()  # pyright: ignore[reportPrivateUsage]
    assert server.calls[-1] == ("move", alone, ROOT)
    assert p.status == f"{alone[:8]} is back under the top level"
    assert "alone" in titles(p)
    assert p.depth[alone] == 0
    assert other in p._targets(p.visible())  # pyright: ignore[reportPrivateUsage]


@pytest.mark.usefixtures("no_terminal")
def test_the_targets_and_the_place_of_the_session(state: State) -> None:
    s = tree()
    server = FakeServer(list(s.values()), state)
    p = picker(server)
    alone, other = s["alone"]["session_id"], s["other"]["session_id"]
    p.selected = alone
    p._pick(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert p.selected == s["root"]["session_id"]
    # Under the root row, the session is at its place at the top level.
    assert titles(p) == ["root work", "a project", "alone", "other project"]
    assert p.depth[alone] == 0
    # Under a collapsed row, it is the only row under it.
    p.selected = other
    assert titles(p) == ["root work", "a project", "other project", "alone"]
    assert p.depth[alone] == 1
    # The targets do not include the session.
    targets = p._targets(p.visible())  # pyright: ignore[reportPrivateUsage]
    assert alone not in targets
    assert targets[0] == s["root"]["session_id"]
    # Esc cancels: nothing is written, and the cursor is on the session.
    p._pick_key(Screen(), 27, p.visible(), p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert (p.picked, p.selected, server.calls) == (None, alone, [])
    assert p.status == f"{alone[:8]}: not moved"
    # Enter on the session's own project writes nothing.
    p._pick(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    p._place(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert server.calls == []
    assert p.status == f"{alone[:8]}: not moved: it is under the root session already"


@pytest.mark.usefixtures("no_terminal")
def test_a_session_with_sessions_under_it_moves_with_them(state: State) -> None:
    s = tree()
    server = FakeServer(list(s.values()), state)
    p = picker(server)
    project = s["p"]["session_id"]
    p.selected = project
    p._pick(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    p.selected = s["other"]["session_id"]
    assert titles(p) == ["root work", "alone", "other project", "a project"]
    line = next(
        x
        for x in p._line(p.visible()[3], 12, 120)
        if "▸" in x[0]  # pyright: ignore[reportPrivateUsage]
    )
    assert line[0].endswith("▸ ")
    # Its sessions are not targets: a move under them makes a cycle.
    targets = p._targets(p.visible())  # pyright: ignore[reportPrivateUsage]
    assert s["t1"]["session_id"] not in targets
    assert s["t2"]["session_id"] not in targets


@pytest.mark.usefixtures("no_terminal")
def test_rows_that_cannot_move(state: State) -> None:
    s = tree()
    done = session("finished", status="done", last=6)
    server = FakeServer([*s.values(), done], state)
    p = picker(server)
    p.selected = s["root"]["session_id"]
    p._pick(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert p.picked is None
    assert p.status == "the root session has no project, so it cannot move"
    p.selected = done["session_id"]
    p._pick(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert p.picked is None
    assert p.status == f"{done['session_id'][:8]} is done, so it is not in the tree"
    # A row with a mark that waits would become `done` during the move.
    p.selected = s["alone"]["session_id"]
    p._mark(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    p._pick(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert p.picked is None
    assert (
        p.status
        == f"{s['alone']['session_id'][:8]} is marked done · u undo, then move it"
    )
    flat = picker(server, tree_mode=False)
    flat.selected = s["alone"]["session_id"]
    flat._pick(flat._current(flat.visible()))  # pyright: ignore[reportPrivateUsage]
    assert flat.status == "moves need a server with projects"


@pytest.mark.usefixtures("no_terminal")
def test_with_no_root_session_the_top_level_is_a_target(state: State) -> None:
    p_ = session("a project")
    task = session("a task", under=p_, last=1)
    task["state"]["project"] = {  # pyright: ignore[reportGeneralTypeIssues]
        "project": p_["session_id"],
        "rule": "origin",
        "seq": 0,
    }
    server = FakeServer([p_, task], state)
    p = picker(server)
    p.selected = p_["session_id"]
    p._toggle(p._current(p.visible()), curses.KEY_RIGHT)  # pyright: ignore[reportPrivateUsage]
    p.selected = task["session_id"]
    p._pick(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert p.selected == p_["session_id"]
    p._pick_key(Screen(), curses.KEY_UP, p.visible(), p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert p.selected == attach.PICK_TOP
    # At the top level, the newer session is first.
    assert titles(p) == ["a task", "a project"]
    assert p.depth[task["session_id"]] == 0
    screen = Screen(-1)
    with pytest.raises(IndexError):
        p._main(screen)  # pyright: ignore[reportPrivateUsage]
    assert lines(screen)[1] == "  top level"
    p._pick_key(Screen(), 10, p.visible(), p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert server.calls == [("move", task["session_id"], ROOT)]


@pytest.mark.usefixtures("no_terminal")
def test_a_refused_move_shows_the_error(state: State) -> None:
    s = tree()
    server = FakeServer(list(s.values()), state)
    server.refuse = "a1b2c3d4: not moved: cycle"
    p = picker(server)
    p.selected = s["alone"]["session_id"]
    p._pick(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    p.selected = s["other"]["session_id"]
    p._place(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert p.status == "a1b2c3d4: not moved: cycle"
    assert p.marks == []
    assert titles(p) == ["root work", "a project", "alone", "other project"]
