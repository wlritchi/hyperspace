"""The new session editor. Import the terminal library only for a
new session, so hooks and the attach list do not pay its startup cost."""

from __future__ import annotations

import re
import uuid
from dataclasses import replace
from datetime import datetime

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.containers import HorizontalAlign
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.widgets import Frame, TextArea

from hyperspace_client.prompt import Destinations, Draft, Drafts, Option
from hyperspace_client.status import printable

_WORD = re.compile(r"(?<!\S)@((?:\\ |[^\s@])*)$")
_ROWS = 6


def line(text: str) -> str:
    return " ".join(printable(text).split())


def compose(targets: Destinations, fresh: Draft, drafts: Drafts) -> Draft | None:
    return editor_app(targets, fresh, drafts).run()


def editor_app(
    targets: Destinations, fresh: Draft, drafts: Drafts
) -> Application[Draft | None]:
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
        height=Dimension(min=1, max=12),
        dont_extend_height=True,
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
        return (
            f"{title}   {line(item.harness + model)}   ·   {line(item.host)}"
            f"\n{line(item.workspace) or '@ choose a directory'}   ·   Project  {line(project)}"
        )

    preview = Window(
        FormattedTextControl(lambda: printable(highlighted().text), focusable=True),
        wrap_lines=True,
        height=Dimension(min=1, max=12),
        dont_extend_height=True,
        always_hide_cursor=True,
    )

    def draft_heading() -> StyleAndTextTuples:
        if browsing:
            hint = "↑↓ move   Enter open   Ctrl+D delete"
        else:
            hint = "Ctrl+R browse" if buf.text else "↑ or Ctrl+R browse"
        return [("bold", f"  Drafts ({len(saved)})"), ("dim", f"    {hint}")]

    def draft_rows() -> StyleAndTextTuples:
        rows: StyleAndTextTuples = []
        count = len(saved) + 1
        # Count up from the bottom. The selector adds row zero for a new prompt.
        height = draft_height()
        start = max(0, at - height + 1) if browsing else 1
        for i in reversed(range(start, min(count, start + height))):
            selected = browsing and i == at
            style = "reverse bold" if selected else ""
            if rows:
                rows.append(("", "\n"))
            rows.append((style, "  › " if selected else "    "))
            if i:
                item = saved[i - 1]
                stamp = datetime.fromtimestamp(item.updated).strftime("%b %d %H:%M")
                rows.append((style or "dim", stamp + "  "))
                rows.append((style, line(item.text)[:110]))
            else:
                rows.append((style, "+ New prompt"))
        return rows

    def draft_height() -> int:
        height = get_app().output.get_size().rows
        limit = height - 9 if browsing else height // 5
        return min(_ROWS, max(1, limit), len(saved) + int(browsing))

    def completions() -> StyleAndTextTuples:
        rows: StyleAndTextTuples = []
        compact = get_app().output.get_size().columns < 80
        start = max(0, at - _ROWS + 1)
        for i in range(start, min(len(options), start + _ROWS)):
            opt = options[i]
            if rows:
                rows.append(("", "\n"))
            if i == at:
                # A short terminal can fit fewer than _ROWS matches.
                rows.append(("[SetCursorPosition]", ""))
            style = "reverse bold" if i == at else ""
            rows.append((style, "› " if i == at else "  "))
            if compact:
                rows.append((style, f"@{line(opt.name)}  {opt.kind}  "))
            else:
                rows.append((style, f"@{line(opt.name):<19}  {opt.kind:<10}  "))
            rows.append((style or "dim", printable(opt.detail).replace("\n", " ")))
        return rows

    def help_text() -> str:
        if browsing:
            if confirm:
                return "  Press Ctrl+D again to delete this draft"
            return (
                "  Enter resume   Esc back to editor"
                if at
                else "  Enter new prompt   Esc back to editor"
            )
        if options:
            return (
                f"  ↑↓ {at + 1}/{len(options)}   Tab or Enter select   Esc keep as text"
            )
        action = "send" if buf.text.strip() else "open"
        if get_app().output.get_size().columns < 78:
            return f"  Enter {action}  @ select  Ctrl+R drafts  Esc save"
        return (
            f"  Enter {action}  \\↵ newline  @ select  Ctrl+R drafts"
            "  Esc save  Ctrl+C cancel"
        )

    keys = KeyBindings()
    active = Condition(lambda: browsing or bool(options))

    @keys.add("up", filter=active)
    @keys.add("c-p", filter=active)
    @keys.add("down", filter=active)
    @keys.add("c-n", filter=active)
    def move(event: KeyPressEvent) -> None:
        nonlocal at, confirm, error
        confirm = False
        error = ""
        step = -1 if event.key_sequence[-1].key in ("up", "c-p") else 1
        if browsing:
            at = (at - step) % (len(saved) + 1)
        else:
            at = (at + step) % len(options)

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
            error = "Several matches. Use ↑↓ then Tab to choose."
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

    @keys.add(
        "up", filter=Condition(lambda: not browsing and not buf.text and bool(saved))
    )
    def newest(event: KeyPressEvent) -> None:
        nonlocal at
        browse(event)
        at = 1 if saved else 0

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

    # Keep the editor at its content height, including soft wraps. The
    # space below the card absorbs spare rows as the menu opens and closes.
    content = HSplit(
        [
            Window(
                FormattedTextControl(header),
                height=Dimension(min=1, max=4),
                wrap_lines=True,
                style="bold",
                dont_extend_height=True,
            ),
            Window(height=1, char="─", style="dim"),
            ConditionalContainer(editor, filter=editing),
            ConditionalContainer(preview, filter=~editing),
            ConditionalContainer(
                Window(
                    FormattedTextControl(lambda: "! " + line(error)),
                    height=Dimension(min=1, max=3),
                    wrap_lines=True,
                    style="bold ansiyellow",
                    dont_extend_height=True,
                ),
                filter=Condition(lambda: bool(error)),
            ),
            ConditionalContainer(
                Window(
                    FormattedTextControl(completions),
                    height=Dimension(min=1, max=_ROWS),
                    dont_extend_height=True,
                    always_hide_cursor=True,
                ),
                filter=Condition(lambda: bool(options)),
            ),
        ]
    )
    card = Frame(VSplit([Window(width=1), content, Window(width=1)]))
    draft_list = HSplit(
        [
            Window(FormattedTextControl(draft_heading), height=1),
            Window(FormattedTextControl(draft_rows), height=draft_height),
        ]
    )

    @Condition
    def show_drafts() -> bool:
        return browsing or (bool(saved) and get_app().output.get_size().rows >= 11)

    panel = HSplit(
        [
            ConditionalContainer(draft_list, filter=show_drafts),
            card,
            Window(
                FormattedTextControl(help_text),
                height=Dimension(min=1, max=2),
                wrap_lines=True,
                style="dim",
                dont_extend_height=True,
            ),
        ],
        width=lambda: max(1, min(104, get_app().output.get_size().columns - 4)),
    )
    body = HSplit(
        [
            Window(
                height=lambda: max(
                    0, min(5, (get_app().output.get_size().rows - 18) // 3)
                )
            ),
            VSplit([panel], align=HorizontalAlign.CENTER),
            Window(),
        ]
    )
    app = Application[Draft | None](
        layout=Layout(body, focused_element=editor), key_bindings=keys, full_screen=True
    )
    app.timeoutlen = 0.25
    return app
