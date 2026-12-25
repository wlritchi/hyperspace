# vim: filetype=python
"""The tree of projects in the attach list (see "The attach list" in the
projects spec): the root row, the indent, the markers, the summary of a
collapsed row, the keys, the expanded rows in the state, the flat filter,
and the project question of `n`."""

from __future__ import annotations

import curses
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hyperspace_client import attach
from hyperspace_client.attach import Picker, rows
from hyperspace_client.cli import status_row
from hyperspace_client.state import State
from hyperspace_protocol import SessionSummary
from test_e2e_attach import H, Recorder, Screen, run_now, summary


@pytest.fixture
def no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("curs_set", "set_escdelay", "endwin"):
        monkeypatch.setattr(curses, name, lambda *_: None)


@pytest.fixture
def state(tmp_path: Path) -> Iterator[State]:
    s = State(tmp_path / "state")
    yield s
    s.close()


def session(
    title: str,
    status: str = "working",
    reason: str | None = None,
    under: SessionSummary | None = None,
    root: bool = False,
    last: int = 0,
) -> SessionSummary:
    s = summary({"state": "held", "host": "laptop"}, title=title)
    event: dict[str, Any] = {"seq": 1, "status": status}
    if reason is not None:
        event["reason"] = reason
    st: Any = s["state"]
    st["status"] = event
    st["liveness"] = {
        "state": "live",
        "host": "laptop",
        "since": "2026-11-29T10:00:00Z",
    }
    st["last_append"] = f"2026-11-29T10:{last:02d}:00Z"
    st["project"] = {"project": "root", "rule": "default", "seq": 0}
    if root:
        st["project"]["root"] = True
    st["shown_under"] = (
        None
        if under is None
        else {
            "harness": H,
            "session_id": under["session_id"],
            "title": under["metadata"]["title"],
        }
    )
    return s


def picker(found: list[SessionSummary], state: State) -> tuple[Picker, Recorder]:
    recorder = Recorder()
    recorder.ctx = SimpleNamespace(state=state, host="laptop")  # type: ignore[attr-defined]
    listed = rows(found, {}, "laptop")
    p = Picker(
        lambda: listed,
        recorder,  # pyright: ignore[reportArgumentType]
        # A fixed time: the rows do not become stalled.
        lambda s: status_row(s, 1_800_000_000.0, 1e12),
        lambda sid: sid,
        tree_mode=True,
        run_load=run_now,
    )
    p.refresh()
    return p, recorder


def tree() -> dict[str, SessionSummary]:
    root = session("root work", status="done", root=True)
    p = session("a project", under=root, last=1)
    t1 = session("task one", status="ready", reason="asked", under=p, last=2)
    t2 = session("task two", under=p, last=3)
    t3 = session("deep task", status="ready", under=t2, last=4)
    alone = session("alone", status="ready", reason="idle", last=5)
    return {"root": root, "p": p, "t1": t1, "t2": t2, "t3": t3, "alone": alone}


def titles(p: Picker) -> list[str]:
    return [r.title for r in p.visible()]


@pytest.mark.usefixtures("no_terminal")
def test_rows_are_collapsed_under_the_root_row(state: State) -> None:
    s = tree()
    p, _ = picker(list(s.values()), state)
    assert titles(p) == ["root work", "a project", "alone"]
    screen = Screen(-1, ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    text = list(screen.lines.values())
    assert not any("This host" in line for line in text)
    root_line = next(line for line in text if "root work" in line)
    project_line = next(line for line in text if "a project" in line)
    assert "▸" not in root_line
    # The summary counts all sessions under the row, at each depth, and the
    # statuses that need the user.
    assert "▸ a project" in project_line
    assert " 3 · " in project_line
    assert project_line.rstrip().split("  ")[-2].strip() == "3 · 2 ready"
    assert "→ ← expand" in text[-1]


@pytest.mark.usefixtures("no_terminal")
def test_the_keys_expand_and_collapse(state: State) -> None:
    s = tree()
    p, _ = picker(list(s.values()), state)
    p.selected = s["p"]["session_id"]
    screen = Screen(curses.KEY_RIGHT, ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    # "task two" is first: it is working, but a ready session is under it.
    assert titles(p) == ["root work", "a project", "task two", "task one", "alone"]
    line = next(x for x in screen.lines.values() if "task two" in x)
    assert "  ▸ task two" in line
    # The state keeps the expanded rows for the next run.
    again, _ = picker(list(s.values()), state)
    assert titles(again) == titles(p)
    # ← on a row with no sessions under it selects its project's row; ←
    # on an expanded row collapses it.
    p.selected = s["t1"]["session_id"]
    p._toggle(p._current(p.visible()), curses.KEY_LEFT)  # pyright: ignore[reportPrivateUsage]
    assert p.selected == s["p"]["session_id"]
    p._toggle(p._current(p.visible()), ord("h"))  # pyright: ignore[reportPrivateUsage]
    assert titles(p) == ["root work", "a project", "alone"]
    # ← on a session under the root session selects the root row.
    p._toggle(p._current(p.visible()), ord("h"))  # pyright: ignore[reportPrivateUsage]
    assert p.selected == s["root"]["session_id"]
    p._expand_all()  # pyright: ignore[reportPrivateUsage]
    assert titles(p) == [
        "root work",
        "a project",
        "task two",
        "deep task",
        "task one",
        "alone",
    ]
    p._expand_all()  # pyright: ignore[reportPrivateUsage]
    assert titles(p) == ["root work", "a project", "alone"]


@pytest.mark.usefixtures("no_terminal")
def test_the_filter_gives_a_flat_list_with_the_path(state: State) -> None:
    s = tree()
    p, _ = picker(list(s.values()), state)
    p.text = "task"
    assert titles(p) == ["task two", "deep task", "task one"]
    screen = Screen(-1, ord("q"))
    p.text = "deep"
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    line = next(x for x in screen.lines.values() if "deep task" in x)
    assert "a project › task two › deep task" in line
    grey = attach.Picker._color(p, "grey")  # pyright: ignore[reportPrivateUsage]
    attrs = next(a for y, a in screen.attrs.items() if "deep task" in screen.lines[y])
    assert any(t == "a project › task two › " and attr & grey for t, attr in attrs)


@pytest.mark.usefixtures("no_terminal")
def test_the_filter_puts_the_host_then_the_title_then_the_note_first(
    state: State,
) -> None:
    hosted = session("hosted", last=1)
    st: Any = hosted["state"]
    st["lease"]["host"] = st["liveness"]["host"] = "beryl"
    noted = session("noted", last=2)
    st = noted["state"]
    st["status"]["note"] = "waits for beryl"
    titled = session("deploy to beryl", last=3)
    p, _ = picker([hosted, noted, titled], state)
    # The tree has the newest row first.
    assert titles(p) == ["deploy to beryl", "noted", "hosted"]
    p.text = "beryl"
    assert titles(p) == ["hosted", "deploy to beryl", "noted"]


@pytest.mark.usefixtures("no_terminal")
def test_n_offers_the_projects(state: State) -> None:
    s = tree()
    p, recorder = picker(list(s.values()), state)
    p.selected = s["p"]["session_id"]
    screen = Screen(curses.KEY_RIGHT, curses.KEY_DOWN, ord("n"), ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    choices: list[Any] = recorder.project_choices  # type: ignore[attr-defined]
    # The selected row is the default. A choice shows the title, and the
    # short id in grey.
    t2, project = s["t2"]["session_id"], s["p"]["session_id"]
    assert [(c.value, c.label, c.note) for c in choices] == [
        (t2, "task two", t2[:8]),
        (project, "a project", project[:8]),
        ("root", "", "the root session"),
    ]
    # A project row at the top level: the row first, then the root session.
    p.selected = project
    choices = p._project_choices(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert [c.value for c in choices] == [project, s["root"]["session_id"], "root"]
    p.selected = s["root"]["session_id"]
    choices = p._project_choices(p._current(p.visible()))  # pyright: ignore[reportPrivateUsage]
    assert [c.value for c in choices] == ["root"]


def test_a_session_with_no_title_shows_its_short_id() -> None:
    sid = "4edc2eb2-7005-4742-a939-64889d702093"
    choice = attach._session_choice(sid, "")  # pyright: ignore[reportPrivateUsage]
    assert (choice.value, choice.label, choice.note) == (sid, "4edc2eb2", "")


def test_a_server_without_projects_keeps_the_groups(state: State) -> None:
    s = tree()
    p, _ = picker(list(s.values()), state)
    p.tree_mode = False
    assert {r.group for r in p.visible()} == {"here"}
    assert len(p.visible()) == 6


@pytest.mark.usefixtures("no_terminal")
def test_a_done_root_row_is_grey_and_a_row_can_have_a_via_tag(state: State) -> None:
    s = tree()
    st: Any = s["alone"]["state"]
    st["via"] = {"harness": H, "session_id": "x", "title": "a done step"}
    p, _ = picker(list(s.values()), state)
    screen = Screen(-1, ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    grey = attach.Picker._color(p, "grey")  # pyright: ignore[reportPrivateUsage]
    y = next(y for y, line in screen.lines.items() if "root work" in line)
    assert any(t.startswith("root work") and a & grey for t, a in screen.attrs[y])
    y = next(y for y, line in screen.lines.items() if "alone" in line)
    assert "[via a done step]" in screen.lines[y]


def done_rows() -> list[SessionSummary]:
    old = session("old done", status="done", last=6)
    new = session("new done", status="done", last=7)
    st: Any = new["state"]
    st["via"] = {"harness": H, "session_id": "x", "title": "a done step"}
    return [old, new]


@pytest.mark.usefixtures("no_terminal")
def test_recently_done_rows_show_below_the_tree(state: State) -> None:
    s = tree()
    p, _ = picker([*done_rows(), *s.values()], state)
    # The done root row stays at the top. The other done rows follow the
    # tree, the newest first.
    assert titles(p) == ["root work", "a project", "alone", "new done", "old done"]
    screen = Screen(-1, ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    text = list(screen.lines.values())
    assert "· 6 open sessions ·" in text[0]
    heading = text.index(next(x for x in text if x.startswith("Recently done")))
    assert "alone" in text[heading - 1] and "new done" in text[heading + 1]
    # A done row has no via tag and no place in the tree.
    assert "[via" not in text[heading + 1]
    p.selected = next(r.session_id for r in p.visible() if r.title == "new done")
    p._toggle(p._current(p.visible()), curses.KEY_LEFT)  # pyright: ignore[reportPrivateUsage]
    assert p.selected == p.visible()[3].session_id
    # The filter also finds the done rows. The done root row stays first.
    p.text = "done"
    assert titles(p) == ["root work", "new done", "old done"]


@pytest.mark.usefixtures("no_terminal")
def test_recently_done_rows_with_no_open_session(state: State) -> None:
    p, _ = picker(done_rows(), state)
    screen = Screen(-1, ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    text = [x.strip() for x in screen.lines.values()]
    assert text[1:3] == ["no open sessions", "Recently done"]
    assert "new done" in text[3] and "old done" in text[4]
    assert "· 0 open sessions ·" in text[0]


@pytest.mark.usefixtures("no_terminal")
def test_recently_done_rows_follow_the_groups(state: State) -> None:
    p, _ = picker([*done_rows(), session("open work")], state)
    p.tree_mode = False
    assert titles(p) == ["open work", "new done", "old done"]
    screen = Screen(-1, ord("q"))
    assert p._main(screen) == 0  # pyright: ignore[reportPrivateUsage]
    text = [x.strip() for x in screen.lines.values()]
    assert text[1] == "This host" and text[3] == "Recently done"


@pytest.mark.usefixtures("no_terminal")
def test_oldest_request_in_each_priority_group_includes_collapsed_rows(
    state: State,
) -> None:
    parent = session("parent", last=1)
    child = session("child", under=parent)
    deep = session("deep", under=child)
    urgent = session("urgent", last=59)
    blocked = session("blocked", last=58)
    other = session("other", last=57)
    idle = session("idle", status="ready", reason="asked")
    for row, when, high, blocks in [
        (deep, 4, 1, 0),
        (urgent, 5, 1, 1),
        (blocked, 2, 0, 1),
        (other, 1, 0, 0),
    ]:
        stamp = f"2026-12-20T00:00:0{when}Z"
        counts: Any = {
            "outstanding": 1,
            "oldest": stamp,
            "urgent": high,
            "blocked": blocks,
        }
        if high:
            counts["oldest_urgent"] = stamp
        if blocks:
            counts["oldest_blocked"] = stamp
        row["state"]["requests"] = counts
    p, _ = picker([idle, other, blocked, urgent, parent, child, deep], state)
    assert titles(p) == ["parent", "urgent", "blocked", "other", "idle"]
    screen = Screen(-1, ord("q"))
    assert p._main(screen) == 0
    line = next(x for x in screen.lines.values() if "parent" in x)
    assert "1 asked !1" in line
    p.by_time = True
    assert titles(p)[0] == "urgent"
