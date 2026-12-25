"""The native prompt, with terminal input and a local state file."""

from __future__ import annotations

import os
import pty
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from prompt_toolkit.application import Application, create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from hyperspace_client import attach, prompt_wire, registry
from hyperspace_client.prompt import Destinations, Draft, Drafts
from hyperspace_client.prompt_view import compose, editor_app
from hyperspace_client.reach import Way, new_argv
from hyperspace_client.state import State
from hyperspace_client.typeahead import Choice
from hyperspace_harness_codex import HARNESS

HERE = "laptop"
HOST = "runner"


@pytest.fixture
def targets(tmp_path: Path) -> Iterator[Destinations]:
    registry.use({**{h.name: h for h in registry.harnesses()}, "codex": HARNESS})
    try:
        yield Destinations(
            HERE,
            str(tmp_path),
            {HERE: ["claude-code", "codex"], HOST: ["codex"]},
            {HERE: str(tmp_path), HOST: "/home/runner"},
            lambda host: (
                ["/home/runner/code", "/srv/work tree"] if host == HOST else []
            ),
            [Choice("root"), Choice("abcdef123", "project", "test project")],
            None,
        )
    finally:
        registry.use(None)


def edit(t: Destinations, keys: str) -> Draft | None:
    # Open a different connection on each call, as for a new command.
    with (
        closing(State(Path(t.cwd))) as state,
        create_pipe_input() as inp,
        create_app_session(input=inp, output=DummyOutput()),
    ):
        # Cancel if a key did not end the editor.
        inp.send_text(keys + "\x03")
        return compose(t, Draft(HERE, "claude-code", t.cwd), Drafts(state, "test"))


def saved(t: Destinations) -> list[Draft]:
    with closing(State(Path(t.cwd))) as state:
        return Drafts(state, "test").recent()


def test_selectors_are_not_sent_to_the_harness(targets: Destinations) -> None:
    draft = edit(
        targets, "@codex @ast\t@runner @code @abcdef\tCheck user@host and @unknown.\r"
    )
    assert draft and draft.host == HOST and draft.workspace == "/home/runner/code"
    assert (draft.harness, draft.model, draft.project) == (
        "codex",
        "gpt-6.3-astra",
        "abcdef123",
    )
    assert draft.text == "Check user@host and @unknown."


@pytest.mark.parametrize("name", ["agy", "gemini", "antigravity"])
def test_harness_aliases_reset_the_model(targets: Destinations, name: str) -> None:
    targets.hosts = {HERE: ["codex", "agy"]}
    draft = edit(targets, f"@astra @{name} task\r")
    assert draft and (draft.harness, draft.model, draft.text) == ("agy", "", "task")


@pytest.mark.parametrize(
    "keys,model",
    [
        ("@neon ", "gemini-4-neon-high"),
        ("@neo\t", "gemini-4-neon-high"),
        ("@neon-xhigh ", "gemini-4-neon-xhigh"),
        ("@carbon ", "gemini-4-carbon-medium"),
        ("@helium ", "gemini-helium-high"),
        ("@hydrogen ", "gemini-4-hydrogen-high"),
        ("@orchestrator-neon ", "gemini-pro-orchestrator-neon"),
        ("@orchestrator-carbon ", "gemini-pro-orchestrator"),
    ],
)
def test_plugin_model_selects_its_harness(
    targets: Destinations, keys: str, model: str
) -> None:
    targets.hosts = {HERE: ["codex", "agy"]}
    draft = edit(targets, keys + "task\r")
    assert draft and (draft.harness, draft.text) == ("agy", "task")
    assert draft.request()["model"] == model


def test_unavailable_harness_has_no_aliases_or_models(targets: Destinations) -> None:
    draft = edit(targets, "@gemini @neon task\r")
    assert draft and draft.text == "@gemini @neon task"


def test_paths_and_changing_the_destination(targets: Destinations) -> None:
    (Path(targets.cwd) / "repo").mkdir()
    draft = edit(targets, "@repo hello\r")
    assert draft and draft.workspace == str(Path(targets.cwd) / "repo")
    draft = edit(targets, "@astra @codex @runner @~/src hello\r")
    assert draft and not draft.model and draft.workspace == "/home/runner/src"
    draft = edit(targets, "@runner @work\thello\r")
    assert draft and draft.workspace == "/srv/work tree"
    # A host change does not give a different host the previous path.
    draft = edit(targets, "@runner hello\r @/srv/other\t\r")
    assert draft and draft.workspace == "/srv/other" and draft.text == "hello "


def test_cursor_movement_newlines_and_paste(targets: Destinations) -> None:
    draft = edit(
        targets,
        "a\x01b\x05\\\rc\x1b[13;2ud\x1b[27;2;13~e\x0af\x1b[200~\n@codex body\nlast\x1b[201~\r",
    )
    assert draft and draft.text == "ba\nc\nd\ne\nf\n@codex body\nlast"
    assert draft.harness == "claude-code"


def test_fresh_prompt_and_draft_switching(targets: Destinations) -> None:
    assert edit(targets, "@astra @runner @code first\x02\x07") is None
    second = edit(targets, "second\r")
    assert second and second.text == "second" and second.host == HERE
    # Save a third, select the oldest and edit it at its saved cursor.
    first = edit(targets, "third\x12" + "\x10" * 3 + "\r!\r")
    assert first and first.text == "firs!t" and first.host == HOST
    assert first.model == "gpt-6.3-astra" and first.workspace == "/home/runner/code"
    assert [d.text for d in saved(targets)] == ["firs!t", "third", "second"]
    with closing(State(Path(targets.cwd))) as state:
        assert not Drafts(state, "another account").recent()
    fresh = edit(targets, "\x12\x10\x04\x04\x0e\rfourth\r")
    assert fresh and fresh.text == "fourth"
    assert [d.text for d in saved(targets)] == ["fourth", "third", "second"]


def test_new_prompt_row_does_not_overwrite_the_previous_one(
    targets: Destinations,
) -> None:
    assert edit(targets, "one\x12\rtwo\x07") is None
    assert [d.text for d in saved(targets)] == ["two", "one"]
    assert edit(targets, "discard\x03") is None
    draft = edit(targets, "\r")
    assert draft and not draft.text
    assert [d.text for d in saved(targets)] == ["two", "one"]


def test_unavailable_draft_stays_a_draft(targets: Destinations) -> None:
    assert edit(targets, "@runner @code unfinished\x07") is None
    targets.hosts = {HERE: ["claude-code"]}
    assert edit(targets, "\x12\x0e\r\r") is None
    [draft] = saved(targets)
    assert draft.host == HOST and draft.text == "unfinished"


def test_remote_message_over_a_terminal(tmp_path: Path) -> None:
    message = "--help\n~.\n'$(command)'\n" + "ø" * 30000
    accepted: list[bool] = []
    sender = prompt_wire.Sender(message, lambda: accepted.append(True))
    master, slave = pty.openpty()
    try:
        script = """from hyperspace_client import prompt_wire
from pathlib import Path
Path("received").write_text(prompt_wire.receive())
prompt_wire.acknowledge()
"""
        code, _ = attach.run_on_terminal(
            [sys.executable, "-c", script],
            str(tmp_path),
            5,
            os.environ,
            stdin=slave,
            stdout=slave,
            sender=sender,
        )
        assert code == 0 and accepted == [True]
        assert (tmp_path / "received").read_text() == message
        os.set_blocking(master, False)
        assert os.read(master, 4096) == prompt_wire.READY + prompt_wire.STARTED
    finally:
        os.close(master)
        os.close(slave)


def test_remote_start_has_no_prompt_argument() -> None:
    for way in (Way("ssh", dest=HOST), Way("kubectl", namespace="n", pod="p")):
        argv = new_argv(
            way,
            "hyperspace",
            "/srv/work tree",
            None,
            harness="codex",
            model="gpt-6.3-astra",
            prompted=True,
        )
        assert "--read-prompt" in " ".join(argv)
        assert "--model=gpt-6.3-astra" in " ".join(argv)


def test_type_a_path_with_spaces(targets: Destinations) -> None:
    draft = edit(targets, "@runner @/srv/my\\ repo hello\r")
    assert draft and draft.text == "hello" and draft.workspace == "/srv/my repo"


def test_a_host_change_keeps_an_explicit_harness(targets: Destinations) -> None:
    # No silent switch to the only harness on this host.
    assert edit(targets, "@claude-code @runner @code task\r\x07") is None
    [draft] = saved(targets)
    assert draft.harness == "claude-code" and draft.host == HOST


@pytest.mark.parametrize("steps", [1, 3, 7])
def test_up_from_an_empty_editor_counts_drafts_from_the_newest(
    targets: Destinations, steps: int
) -> None:
    with closing(State(Path(targets.cwd))) as state:
        drafts = Drafts(state, "test")
        for i in range(8):
            drafts.save(Draft(HERE, "codex", "/tmp", text=f"Draft {i}"))
    draft = edit(targets, "\x1b[A" * steps + "\r\r")
    assert draft and draft.text == f"Draft {8 - steps}"


@pytest.mark.parametrize("height,width", [(13, 64), (40, 140)])
def test_layout_keeps_choices_next_to_the_prompt(
    targets: Destinations, height: int, width: int
) -> None:
    class Output(DummyOutput):
        def get_size(self) -> Size:
            return Size(rows=height, columns=width)

    targets.workspaces = lambda _: ["/one/repo", "/two/repo"]
    frames: list[list[str]] = []
    keys = iter(["\x12", "\x07", "Check @repo ", "\x17@" + "\x0e" * 5])
    with (
        closing(State(Path(targets.cwd))) as state,
        create_pipe_input() as inp,
        create_app_session(input=inp, output=Output()),
    ):
        drafts = Drafts(state, "layout")
        for text in ("First draft", "Second draft"):
            drafts.save(Draft(HERE, "codex", "/tmp", text=text))

        def capture(app: Application[Draft | None]) -> None:
            screen = app.renderer.last_rendered_screen
            if app.is_done or screen is None:
                return
            frames.append(
                [
                    "".join(screen.data_buffer[y][x].char for x in range(width))
                    for y in range(height)
                ]
            )
            inp.send_text(next(keys, "\x03"))

        app = editor_app(targets, Draft(HERE, "codex", "/tmp"), drafts)
        app.after_render += capture
        app.run()

    blank, selector, _, ambiguous, scrolled = frames

    def row(lines: list[str], text: str) -> int:
        return next(i for i, value in enumerate(lines) if text in value)

    assert (
        row(blank, "First draft")
        < row(blank, "Second draft")
        < row(blank, "New session")
    )
    assert (
        row(selector, "First draft")
        < row(selector, "Second draft")
        < row(selector, "› + New prompt")
    )
    assert blank[row(blank, "New session")].startswith("  ")
    prompt = row(ambiguous, "Check @repo")
    assert "Several matches" in ambiguous[prompt + 1]
    assert "/one/repo" in ambiguous[prompt + 2]
    assert row(scrolled, "Check @") < row(scrolled, "› @") < row(scrolled, "6/")
