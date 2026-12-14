"""A typeahead selector. The user types text that filters a list of choices,
as in fzf, and selects a row. A question can also accept a path that the user
types. `hyperspace attach` uses it for the host and the workspace of a new
session (see the attach new session spec)."""

from __future__ import annotations

import curses
import os
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from hyperspace_client.status import printable

# Characters after which a match gets a bonus: the start of a word or of a
# path part.
_SEPARATORS = frozenset("/-_. ")
# The most directories that a completion gives.
COMPLETIONS = 200


@dataclass(frozen=True)
class Choice:
    value: str
    # Dim text after the label, for example the way to a host.
    note: str = ""
    # The text that shows for the choice. Empty: the value.
    label: str = ""


@dataclass(frozen=True)
class Question:
    title: str
    choices: Sequence[Choice]
    # The check of a path that the user types or completes. It gives the
    # value, or raises ValueError with the reason. None: the user can only
    # select a choice.
    typed: Callable[[str], str] | None = None
    # The directories that start with a typed path. They show after the
    # choices.
    complete: Callable[[str], Sequence[str]] | None = None


@dataclass(frozen=True)
class Row:
    value: str
    note: str
    # The characters of the label that match the typed text. A position after
    # the label is in the note, after the two spaces that come before it.
    positions: tuple[int, ...] = ()
    # True for the typed path and for completions: `Question.typed` checks
    # them.
    check: bool = False
    label: str = ""

    @property
    def text(self) -> str:
        """The label, else the value."""
        return self.label or self.value


def is_path(text: str) -> bool:
    return text.startswith(("/", "~"))


def fuzzy(text: str, value: str) -> tuple[int, tuple[int, ...]] | None:
    """The score and the positions of a match of `text` in `value`, or None.
    The characters of `text` must be in `value`, in sequence. Lower case text
    matches either case. A match gets more points for adjacent characters and
    for characters at the start of a word, and fewer for gaps."""
    if not text:
        return 0, ()
    hay = value if any(c.isupper() for c in text) else value.lower()
    # The first match from the left, then the shortest match that ends there.
    end = -1
    for c in text:
        end = hay.find(c, end + 1)
        if end < 0:
            return None
    start = end + 1
    for c in reversed(text):
        start = hay.rfind(c, 0, start)
    positions: list[int] = []
    at = start
    for c in text:
        at = hay.index(c, at)
        positions.append(at)
        at += 1
    score = 0
    for i, p in enumerate(positions):
        score += 16
        if p == 0 or value[p - 1] in _SEPARATORS:
            score += 8
        if i > 0:
            gap = p - positions[i - 1] - 1
            score += 8 if gap == 0 else -min(gap + 2, 10)
    return score, tuple(positions)


def match(text: str, row: Row) -> tuple[int, tuple[int, ...]] | None:
    """The match of `text` in the label of `row`, else in its note. Thus the
    user can find a choice by its title or by its id."""
    m = fuzzy(text, row.text)
    if m is not None or not row.note:
        return m
    m = fuzzy(text, row.note)
    if m is None:
        return None
    start = len(row.text) + 2
    return m[0], tuple(start + p for p in m[1])


def directories(text: str) -> list[str]:
    """The directories on this host whose paths start with `text`. They keep
    the form that the user typed, for example with `~`. A hidden directory
    shows only if the typed name starts with a dot."""
    if not is_path(text):
        return []
    if "/" not in text:
        return [text] if os.path.isdir(os.path.expanduser(text)) else []
    parent, _, start = text.rpartition("/")
    parent += "/"
    try:
        with os.scandir(os.path.expanduser(parent)) as entries:
            names = sorted(
                e.name
                for e in entries
                if e.name.startswith(start)
                and (start.startswith(".") or not e.name.startswith("."))
                and e.is_dir()
            )
    except OSError:
        return []
    return [parent + n for n in names[:COMPLETIONS]]


@dataclass
class Typeahead:
    """The state of a question: the typed text, the rows that match it, and
    the selected row."""

    question: Question
    text: str = ""
    rows: list[Row] = field(default_factory=list[Row])
    at: int = 0
    error: str = ""
    result: str | None = None

    def __post_init__(self) -> None:
        self._match()

    def _match(self) -> None:
        q = self.question
        candidates = [Row(c.value, c.note, label=c.label) for c in q.choices]
        path = q.typed is not None and is_path(self.text)
        if path and q.complete is not None:
            candidates += [Row(p, "", check=True) for p in q.complete(self.text)]
        found: list[tuple[int, int, Row]] = []
        seen: set[str] = set()
        for i, r in enumerate(candidates):
            m = match(self.text, r)
            if r.value in seen or m is None:
                continue
            seen.add(r.value)
            found.append((-m[0], i, Row(r.value, r.note, m[1], r.check, r.label)))
        found.sort(key=lambda f: f[:2])
        self.rows = [r for _, _, r in found]
        # A typed path is the first row, so that Enter gives what the user
        # typed. The user selects a match with the arrows or completes it
        # with Tab.
        if path and self.text not in seen:
            every = tuple(range(len(self.text)))
            self.rows.insert(0, Row(self.text, "typed path", every, check=True))
        self.at = 0

    def press(self, key: int | str) -> bool:
        """Change the state for a key. True when the question has a result.
        The result is None if the user goes back."""
        if key in ("\n", "\r", curses.KEY_ENTER):
            return self._select()
        if key in ("\x1b", "\x07"):
            self.result = None
            return True
        if key in (curses.KEY_UP, "\x10"):
            self.at = max(self.at - 1, 0)
        elif key in (curses.KEY_DOWN, "\x0e"):
            self.at = min(self.at + 1, max(len(self.rows) - 1, 0))
        elif key == "\t":
            self._complete()
        elif key in ("\x7f", "\b", curses.KEY_BACKSPACE):
            self._set(self.text[:-1])
        elif key == "\x15":
            self._set("")
        elif key == "\x17":
            # Ctrl+W: remove the last word or path part.
            text = self.text.rstrip("/ ")
            cut = max(text.rfind("/"), text.rfind(" ")) + 1
            self._set(text[:cut])
        elif isinstance(key, str) and key.isprintable():
            self._set(self.text + key)
        return False

    def _set(self, text: str) -> None:
        self.text = text
        self.error = ""
        self._match()

    def _select(self) -> bool:
        if not self.rows:
            self.error = "no match" if self.text else "nothing to select"
            return False
        row = self.rows[self.at]
        if not row.check or self.question.typed is None:
            self.result = row.value
            return True
        try:
            self.result = self.question.typed(row.value)
        except ValueError as exc:
            self.error = str(exc)
            return False
        return True

    def _complete(self) -> None:
        """Put the selected row in the text, or the first match if the
        selected row is the typed path. A path gets a slash at the end, so
        that the next completion shows the directories in it."""
        rows = [r for r in self.rows if r.text != self.text]
        if not rows:
            return
        row = self.rows[self.at] if self.rows[self.at] in rows else rows[0]
        text = row.text
        if self.question.typed is not None and is_path(text):
            text = text.rstrip("/") + "/"
        self._set(text)


def footer(question: Question) -> str:
    parts = ["type to filter"]
    if question.typed is not None:
        parts += ["/ or ~ starts a path", "tab completes"]
    parts += ["↑↓ move", "enter select", "esc back"]
    return " · ".join(parts)


def draw(win: Any, state: Typeahead) -> None:
    height, width = win.getmaxyx()
    win.erase()
    _put(win, 0, 0, printable(state.question.title), curses.A_BOLD, width)
    body = max(1, height - 4)
    top = max(0, state.at - body + 1)
    for y, i in enumerate(range(top, min(top + body, len(state.rows))), start=2):
        row = state.rows[i]
        selected = i == state.at
        base = curses.A_REVERSE if selected else 0
        x = _put(win, y, 0, "> " if selected else "  ", base, width)
        for j, c in enumerate(row.text):
            bold = curses.A_BOLD if j in row.positions else 0
            x = _put(win, y, x, printable(c), base | bold, width)
        if row.note:
            x = _put(win, y, x, "  ", base | curses.A_DIM, width)
            start = len(row.text) + 2
            for j, c in enumerate(row.note, start=start):
                bold = curses.A_BOLD if j in row.positions else 0
                x = _put(win, y, x, printable(c), base | curses.A_DIM | bold, width)
    if not state.rows:
        _put(win, 2, 2, "no match", curses.A_DIM, width)
    _put(win, height - 2, 0, printable(state.error), curses.A_BOLD, width)
    _put(win, height - 1, 0, footer(state.question), curses.A_DIM, width)
    x = _put(win, 1, 0, "> ", curses.A_BOLD, width)
    x = _put(win, 1, x, printable(state.text), 0, width)
    with suppress(curses.error):
        win.move(1, min(x, width - 1))
    win.refresh()


def _put(win: Any, y: int, x: int, text: str, attr: int, width: int) -> int:
    """Write text that fits the line. Return the column after the text."""
    n = max(0, width - x - 1)
    with suppress(curses.error):
        win.addnstr(y, x, text, n, attr)
    return x + min(len(text), n)


def run(win: Any, state: Typeahead) -> str | None:
    """Read keys until the question has a result."""
    while True:
        draw(win, state)
        try:
            key = win.get_wch()
        except curses.error:
            # A signal, for example after Ctrl+Z and `fg`.
            continue
        if key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            with suppress(curses.error):
                win.resize(curses.LINES, curses.COLS)
            continue
        if state.press(key):
            return state.result


def choose(question: Question) -> str | None:
    """Ask the question on the whole screen. None if the user goes back.

    The question uses its own window, so that it does not change the
    settings of the window of the attach list. It does not set echo and
    cbreak back: curses keeps these settings for the list, and `endwin`
    gives the shell its own settings."""
    curses.initscr()
    cursor = None
    try:
        curses.noecho()
        curses.cbreak()
        curses.set_escdelay(25)
        with suppress(curses.error):
            cursor = curses.curs_set(1)
        win = curses.newwin(0, 0)
        win.keypad(True)
        return run(win, Typeahead(question))
    finally:
        if cursor is not None:
            with suppress(curses.error):
                curses.curs_set(cursor)
        curses.endwin()
