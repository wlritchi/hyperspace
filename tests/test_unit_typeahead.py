# vim: filetype=python
"""The typeahead selector of `hyperspace attach`: the match, the keys, and
the completion of paths."""

from __future__ import annotations

import curses
from pathlib import Path
from typing import Any

import pytest

from hyperspace_client import typeahead
from hyperspace_client.typeahead import (
    Choice,
    Question,
    Typeahead,
    directories,
    fuzzy,
)

HOSTS = Question(
    "host",
    [Choice("laptop", "this host"), Choice("agent-1"), Choice("build-box")],
)


def typed(text: str) -> str:
    if text.startswith("/"):
        return text.rstrip("/") or "/"
    raise ValueError("not absolute")


def paths(*choices: str, complete: Any = None) -> Question:
    return Question("workspace", [Choice(c) for c in choices], typed, complete)


def press(state: Typeahead, keys: str) -> bool:
    done = False
    for key in keys:
        done = state.press(key)
    return done


def values(state: Typeahead) -> list[str]:
    return [r.value for r in state.rows]


def test_fuzzy_needs_the_characters_in_sequence() -> None:
    assert fuzzy("", "anything") == (0, ())
    assert fuzzy("ag1", "agent-1") is not None
    assert fuzzy("1ag", "agent-1") is None


def test_fuzzy_takes_the_shortest_match_and_ignores_case_for_lower_case() -> None:
    m = fuzzy("hs", "/home/x/hyperspace")
    assert m is not None
    # The match in "hyperspace", not from the "h" of "home".
    assert m[1] == (8, 13)
    assert fuzzy("hy", "HYPER") is not None
    assert fuzzy("Hy", "hyper") is None


def test_fuzzy_ranks_adjacent_and_word_start_characters_first() -> None:
    def score(text: str, value: str) -> int:
        m = fuzzy(text, value)
        assert m is not None
        return m[0]

    assert score("box", "build-box") > score("box", "b-o-x")
    assert score("srv", "/srv/far") > score("srv", "/usr/var")


def test_enter_with_no_text_selects_the_first_choice() -> None:
    state = Typeahead(HOSTS)
    assert state.press("\n")
    assert state.result == "laptop"


def test_text_filters_and_ranks_the_choices() -> None:
    state = Typeahead(HOSTS)
    press(state, "bx")
    assert values(state) == ["build-box"]
    press(state, "\x15a")
    # Both match; "agent-1" starts with the "a".
    assert values(state)[0] == "agent-1"
    assert press(state, "\n") and state.result == "agent-1"


def test_arrows_move_and_stop_at_the_ends() -> None:
    state = Typeahead(HOSTS)
    state.press(curses.KEY_UP)
    assert state.at == 0
    for _ in range(5):
        state.press(curses.KEY_DOWN)
    assert state.at == 2
    state.press("\x10")
    assert state.press("\n") and state.result == "agent-1"


def test_escape_goes_back_and_enter_with_no_match_does_not() -> None:
    state = Typeahead(HOSTS)
    assert not press(state, "zzz\n")
    assert state.error == "no match"
    assert state.press("\x1b") and state.result is None


def test_a_question_with_no_path_has_no_typed_row() -> None:
    state = Typeahead(HOSTS)
    press(state, "/x")
    assert state.rows == []


def test_a_typed_path_is_the_first_row_and_is_checked() -> None:
    state = Typeahead(paths("/srv/far", "/home/me"))
    press(state, "/srv")
    assert values(state) == ["/srv", "/srv/far"]
    assert state.rows[0].note == "typed path"
    assert press(state, "/new/\n") and state.result == "/srv/new"


def test_a_typed_path_that_fails_the_check_shows_the_reason() -> None:
    state = Typeahead(paths("/srv/far"))
    assert not press(state, "~x\n")
    assert state.error == "not absolute"
    press(state, "\x7f")
    assert state.error == ""


def test_a_path_equal_to_a_choice_has_no_typed_row() -> None:
    state = Typeahead(paths("/srv/far"))
    press(state, "/srv/far")
    assert values(state) == ["/srv/far"]


def test_tab_completes_the_first_match_with_a_slash() -> None:
    state = Typeahead(paths("/srv/far", "/srv/foo"))
    press(state, "/srv/fo\t")
    assert state.text == "/srv/foo/"
    # Ctrl+W removes the last path part.
    press(state, "\x17")
    assert state.text == "/srv/"


def test_tab_completes_the_selected_row() -> None:
    state = Typeahead(paths("/srv/far", "/srv/foo"))
    press(state, "/srv")
    state.press(curses.KEY_DOWN)
    state.press(curses.KEY_DOWN)
    state.press("\t")
    assert state.text == "/srv/foo/"


def test_completions_show_after_the_choices_and_are_checked() -> None:
    seen: list[str] = []

    def complete(text: str) -> list[str]:
        seen.append(text)
        return ["/srv/far", "/srv/fun/"]

    state = Typeahead(paths("/srv/far", complete=complete))
    press(state, "/srv/f")
    assert values(state) == ["/srv/f", "/srv/far", "/srv/fun/"]
    assert seen[-1] == "/srv/f"
    state.press(curses.KEY_DOWN)
    state.press(curses.KEY_DOWN)
    assert state.press("\n") and state.result == "/srv/fun"
    # No completion for text that is not a path.
    seen.clear()
    Typeahead(paths(complete=complete)).press("f")
    assert seen == []


def test_directories_keep_the_typed_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("alpha", "also", ".hidden", "beta"):
        (tmp_path / name).mkdir()
    (tmp_path / "afile").write_text("")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert directories(f"{tmp_path}/a") == [f"{tmp_path}/alpha", f"{tmp_path}/also"]
    assert directories("~/") == ["~/alpha", "~/also", "~/beta"]
    assert directories("~/.") == ["~/.hidden"]
    assert directories("~") == ["~"]
    assert directories("~/missing/") == []
    assert directories("alpha") == []


class Window:
    """A curses window that gives keys from a list."""

    def __init__(self, *keys: int | str | Exception) -> None:
        self.keys = list(keys)
        self.lines: dict[int, str] = {}

    def getmaxyx(self) -> tuple[int, int]:
        return 10, 60

    def erase(self) -> None:
        self.lines = {}

    def refresh(self) -> None:
        pass

    def move(self, y: int, x: int) -> None:
        pass

    def addnstr(self, y: int, x: int, text: str, n: int, attr: int = 0) -> None:
        line = self.lines.get(y, "").ljust(x)
        self.lines[y] = line[:x] + text[:n]

    def get_wch(self) -> int | str:
        key = self.keys.pop(0)
        if isinstance(key, Exception):
            raise key
        return key


def test_run_draws_the_rows_and_returns_the_selection() -> None:
    win = Window("a", curses.error(), "g", "\n")
    assert typeahead.run(win, Typeahead(HOSTS)) == "agent-1"
    assert win.lines[0] == "host"
    assert win.lines[1] == "> ag"
    assert win.lines[2] == "> agent-1"
    assert "esc back" in win.lines[9]


SID = "f9e25f5c-0d3a-4b8e-9c1f-6a2b7d4e8f01"
PROJECTS = Question(
    "project",
    [
        Choice("ae2384d2-1111-4222-8333-944455556666", "ae2384d2", "root coordinator"),
        Choice(SID, "f9e25f5c", "Agent infrastructure coordinator"),
        Choice("root", "the root session"),
    ],
)


def test_text_filters_on_the_label_and_the_result_is_the_value() -> None:
    state = Typeahead(PROJECTS)
    assert [r.text for r in state.rows][:2] == [
        "root coordinator",
        "Agent infrastructure coordinator",
    ]
    press(state, "agent")
    assert values(state) == [SID]
    assert state.rows[0].positions == (0, 1, 2, 3, 4)
    assert press(state, "\n") and state.result == SID


def test_text_that_matches_no_label_filters_on_the_note() -> None:
    state = Typeahead(PROJECTS)
    press(state, "f9e2")
    assert values(state) == [SID]
    # The positions are after the label and the two spaces.
    start = len("Agent infrastructure coordinator") + 2
    assert state.rows[0].positions == tuple(range(start, start + 4))


def test_tab_completes_the_label() -> None:
    state = Typeahead(PROJECTS)
    press(state, "infra\t")
    assert state.text == "Agent infrastructure coordinator"
    assert values(state) == [SID]


def test_run_draws_the_label_and_the_note() -> None:
    win = Window("f", "9", "\n")
    assert typeahead.run(win, Typeahead(PROJECTS)) == SID
    assert win.lines[2] == "> Agent infrastructure coordinator  f9e25f5c"
