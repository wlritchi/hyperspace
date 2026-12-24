"""The full-screen prompt editor. Import the terminal library only for a
new session, so hooks and the attach list do not pay its startup cost."""

from __future__ import annotations

import re
import uuid
from dataclasses import replace
from datetime import datetime

from prompt_toolkit.application import Application
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.widgets import TextArea

from hyperspace_client.prompt import Destinations, Draft, Drafts, Option
from hyperspace_client.status import printable

_WORD = re.compile(r"(?<!\S)@((?:\\ |[^\s@])*)$")
_ROWS = 6


def line(text: str) -> str:
    return " ".join(printable(text).split())


def compose(targets: Destinations, fresh: Draft, drafts: Drafts) -> Draft | None:
    draft = replace(fresh)
    saved = drafts.recent()
    browsing = False
    confirm = False
    error = ""
    at = 0
    options: list[Option] = []
    word = ""
    editing = Condition(lambda: not browsing)
    editor = TextArea(
        multiline=True,
        wrap_lines=True,
        prompt="› ",
        height=Dimension(min=1, weight=1),
    )
    buf = editor.buffer

    def update(_: object = None) -> None:
        nonlocal word, options, at, error
        at, error, word, options = 0, "", "", []
        doc = buf.document
        match = _WORD.search(doc.current_line_before_cursor)
        if (
            not browsing
            and match
            and (not doc.current_char or doc.current_char.isspace())
        ):
            word = match[0]
            options = targets.options(draft, match[1].replace("\\ ", " "))

    buf.on_text_changed += update
    buf.on_cursor_position_changed += update

    def highlighted() -> Draft:
        return saved[at - 1] if at else fresh

    def header() -> str:
        item = highlighted() if browsing else draft
        model = f" / {item.model}" if item.model else ""
        project = next(
            (p.label for p in targets.projects if p.value == item.project and p.label),
            item.project,
        )
        title = "Draft" if item.updated else "New session"
        if browsing:
            title = f"Drafts ({len(saved)})"
        return (
            f"  {title}   {line(item.harness + model)}   ·   {line(item.host)}"
            f"\n  {line(item.workspace) or '@ choose a directory'}   ·   Project  {line(project)}"
        )

    preview = Window(
        FormattedTextControl(lambda: printable(highlighted().text), focusable=True),
        wrap_lines=True,
        height=Dimension(min=1, weight=1),
        always_hide_cursor=True,
    )

    def menu() -> StyleAndTextTuples:
        rows: StyleAndTextTuples = []
        start = max(0, at - _ROWS + 1)
        count = len(saved) + 1 if browsing else len(options)
        for i in range(start, min(count, start + _ROWS)):
            if browsing:
                text = "+ New prompt"
                if i:
                    item = saved[i - 1]
                    stamp = datetime.fromtimestamp(item.updated).strftime("%b %d %H:%M")
                    text = f"{stamp}  {line(item.text)[:100]}"
            else:
                opt = options[i]
                text = f"@{opt.name:<16}  {opt.kind:<10}  {opt.detail}"
            if rows:
                rows.append(("", "\n"))
            rows.append(
                (
                    "reverse bold" if i == at else "",
                    (" › " if i == at else "   ") + printable(text).replace("\n", " "),
                )
            )
        return rows

    def help_text() -> str:
        if error:
            return "  " + line(error)
        if browsing:
            if confirm:
                return "  Press Ctrl+D again to delete this draft"
            return "  ↑↓ move   Enter open   Ctrl+D delete   Esc back"
        if options:
            return (
                f"  ↑↓ {at + 1}/{len(options)}   Tab or Enter select   Esc keep as text"
            )
        action = "send" if buf.text.strip() else "open"
        return (
            f"  Enter {action}  \\↵ newline  @ select  Ctrl+R drafts ({len(saved)})"
            "  Esc save  Ctrl+C cancel"
        )

    keys = KeyBindings()
    active = Condition(lambda: browsing or bool(options))

    @keys.add("up", filter=active)
    @keys.add("c-p", filter=active)
    @keys.add("down", filter=active)
    @keys.add("c-n", filter=active)
    def move(event: KeyPressEvent) -> None:
        nonlocal at, confirm
        confirm = False
        step = -1 if event.key_sequence[-1].key in ("up", "c-p") else 1
        at = (at + step) % (len(saved) + 1 if browsing else len(options))

    def select() -> None:
        nonlocal error, options
        try:
            targets.select(draft, options[at])
        except ValueError as exc:
            error = str(exc)
            return
        buf.delete_before_cursor(len(word))
        options = []

    @keys.add(" ", filter=Condition(lambda: bool(options) and not browsing))
    def space(event: KeyPressEvent) -> None:
        nonlocal error
        exact = [o for o in options if o.name == word[1:].replace("\\ ", " ")]
        if word.endswith("\\"):
            buf.insert_text(" ")
        elif exact == [options[at]]:
            select()
        elif len(exact) > 1:
            error = "Several matches. Use the arrows and Tab to select, or Esc to keep the text."
        else:
            buf.insert_text(" ")

    def save() -> None:
        draft.text, draft.cursor = buf.text, buf.cursor_position
        drafts.save(draft)

    @keys.add("c-r")
    def browse(event: KeyPressEvent) -> None:
        nonlocal browsing, at, saved, confirm
        if not browsing:
            save()
            saved = drafts.recent()
        browsing, confirm, at = not browsing, False, 0
        event.app.layout.focus(preview if browsing else editor)
        update()

    @keys.add("c-d", filter=Condition(lambda: browsing))
    def delete(event: KeyPressEvent) -> None:
        nonlocal at, confirm, draft
        if not at:
            return
        if not confirm:
            confirm = True
            return
        item = saved.pop(at - 1)
        drafts.remove(item)
        if item.key == draft.key:
            draft = replace(fresh, key=uuid.uuid4().hex)
            buf.reset()
        at = min(at, len(saved))
        confirm = False

    @keys.add("escape")
    @keys.add("c-g")
    def back(event: KeyPressEvent) -> None:
        nonlocal options, error
        if browsing:
            browse(event)
        elif options:
            options, error = [], ""
        else:
            save()
            event.app.exit()

    @keys.add("c-c")
    def cancel(event: KeyPressEvent) -> None:
        event.app.exit()

    @keys.add("c-j", filter=editing)
    @keys.add("escape", "enter", filter=editing)
    @keys.add("escape", "[", "1", "3", ";", "2", "u", filter=editing)
    def newline(event: KeyPressEvent) -> None:
        buf.insert_text("\n")

    @keys.add("tab")
    @keys.add("enter")
    def accept(event: KeyPressEvent) -> None:
        nonlocal browsing, draft, error
        if browsing:
            draft = saved[at - 1] if at else replace(fresh, key=uuid.uuid4().hex)
            browsing = False
            event.app.layout.focus(editor)
            buf.reset(Document(draft.text, draft.cursor))
            update()
        elif event.data == "\x1b[27;2;13~":
            newline(event)
        elif options:
            select()
        elif event.key_sequence[-1].key == "c-i":
            buf.insert_text("\t")
        elif buf.document.char_before_cursor == "\\":
            buf.delete_before_cursor(1)
            newline(event)
        else:
            draft.text, draft.cursor = buf.text, buf.cursor_position
            try:
                targets.check(draft)
            except ValueError as exc:
                error = str(exc)
                return
            save()
            event.app.exit(result=draft)

    body = HSplit(
        [
            Window(
                FormattedTextControl(header),
                height=Dimension(min=2, max=4),
                wrap_lines=True,
                style="bold",
                dont_extend_height=True,
            ),
            Window(height=1, char="─", style="dim"),
            ConditionalContainer(editor, filter=editing),
            ConditionalContainer(preview, filter=~editing),
            Window(
                FormattedTextControl(menu),
                height=Dimension(max=_ROWS),
                dont_extend_height=True,
            ),
            Window(
                FormattedTextControl(help_text),
                height=Dimension(min=1, max=3),
                wrap_lines=True,
                style="reverse",
                dont_extend_height=True,
            ),
        ]
    )
    app = Application[Draft | None](
        layout=Layout(body, focused_element=editor), key_bindings=keys, full_screen=True
    )
    app.timeoutlen = 0.25
    return app.run()
