# vim: filetype=python
"""The core of the hook events: the brief from the words of each harness,
and the one state machine. See "Hook events" in the harness plugins spec."""

from pathlib import Path

import pytest

from hyperspace_client import launch_common
from hyperspace_client.builtin.agy.plugin import VOCABULARY as AGY
from hyperspace_client.builtin.claude_code.plugin import VOCABULARY as CLAUDE_CODE
from hyperspace_client.harness_api import HookEvent, HookKind, LocalSession, Vocabulary
from hyperspace_client.hook_core import _wake_rule, session_brief
from hyperspace_client.status import Known, transition

SID = "11111111-1111-1111-1111-111111111111"
SESSION = LocalSession("h", SID, Path("/t"))

# The expected text of each brief, written out in full, so that a change of
# the core text of the brief fails these tests.
CLAUDE_CODE_BRIEF = (
    f"[hyperspace] Hyperspace tracks this session ({SID}). The "
    "user reads the list of open sessions as a backlog of tasks:\n"
    "\n"
    "- One session is one unit of work. Start follow-up work as a new "
    "session. Before you start one, or when you find work that is not "
    "the task of this session, load the skill hyperspace:followups.\n"
    "- When the work of this session is complete (pushed, merged, or "
    "in a PR that does not need this session), and each follow-up has "
    "started, run `hyperspace done --note '<one-line outcome>'`. If a "
    "follow-up failed to start, do not mark the session done.\n"
    "- Before you end a turn to wait for an event, run "
    "`hyperspace status waiting --wake <kind> --note '<what you wait "
    "for>'`. The kind is `local` if the event comes from inside this "
    "process (a cron, a Monitor, a background task), else `message` "
    "(a message, a PR notification). While you wait, do not use "
    "AskUserQuestion: it holds the turn open, so wakes and messages "
    "cannot arrive. The skill hyperspace:session-status has the "
    "details."
)
AGY_BRIEF = (
    f"[hyperspace] Hyperspace tracks this session ({SID}). The "
    "user reads the list of open sessions as a backlog of tasks:\n"
    "\n"
    "- One session is one unit of work. Start follow-up work as a new "
    "session. Before you start one, or when you find work that is not "
    "the task of this session, read the skill hyperspace:followups.\n"
    "- When the work of this session is complete (pushed, merged, or "
    "in a PR that does not need this session), and each follow-up has "
    "started, run `hyperspace done --note '<one-line outcome>'`. If a "
    "follow-up failed to start, do not mark the session done.\n"
    "- Before you end a turn to wait for an event, run "
    "`hyperspace status waiting --wake <kind> --note '<what you wait "
    "for>'`. The kind is `local` if the event comes from inside this "
    "agy process (a background task or a subagent), else `message` "
    "(a message, a PR notification). While you wait, do not use "
    "ask_question: it holds the turn open, so wakes and messages "
    "cannot arrive. The skill hyperspace:session-status has the "
    "details.\n"
    "- Run `hyperspace` commands with `BypassSandbox: true`: the CLI "
    "needs the Hyperspace configuration, local state, and network "
    "access, which agy's terminal sandbox blocks."
)


@pytest.mark.parametrize(
    ("vocabulary", "expected"),
    [(CLAUDE_CODE, CLAUDE_CODE_BRIEF), (AGY, AGY_BRIEF)],
    ids=["claude-code", "agy"],
)
def test_the_brief_of_each_harness_is_the_text_of_before(
    vocabulary: Vocabulary, expected: str
) -> None:
    assert session_brief(vocabulary, SID) == expected


def test_the_brief_takes_the_words_of_the_harness() -> None:
    words = Vocabulary(
        ask_tool="ask_tool_x",
        skill_verb="open",
        local_events="this program (a timer)",
        brief_lines=("One more line.", "And another."),
    )
    brief = session_brief(words, SID)
    assert "open the skill hyperspace:followups" in brief
    assert "comes from inside this program (a timer), else" in brief
    assert "do not use ask_tool_x:" in brief
    assert brief.endswith("details.\n- One more line.\n- And another.")


def _event(kind: HookKind, **fields: object) -> HookEvent:
    return HookEvent(kind, "x", SESSION, **fields)  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize(
    ("event", "current", "expected"),
    [
        (_event("TurnStart"), ("done", None), ("working", True)),
        (_event("TurnStart", by_user=False), ("done", None), None),
        (_event("TurnStart", by_user=False), ("ready", "idle"), ("working", False)),
        (_event("TurnStart"), ("working", None), None),
        (_event("Activity"), ("ready", "idle"), ("working", False)),
        (_event("Activity"), ("working", None), None),
        (_event("AskStart", ask="permission"), ("working", None), ("ready", False)),
        (_event("AskStart"), ("done", None), None),
        (_event("AskEnd"), ("ready", "asked"), ("working", False)),
        (_event("AskEnd"), ("ready", "idle"), None),
        (_event("TurnEnd", pending=True), ("working", None), ("waiting", False)),
        (_event("TurnEnd"), ("working", None), ("ready", False)),
        (_event("AskStart", subagent=True), ("working", None), None),
        (_event("Compact", phase="pre"), ("working", None), None),
        (_event("ChildEnd"), ("working", None), None),
        (_event("SessionStart", source="resume"), ("ready", "idle"), None),
        (_event("SessionEnd"), ("working", None), None),
        (_event("Notices"), ("working", None), None),
        (_event("Other"), ("ready", "idle"), None),
    ],
)
def test_the_one_machine(
    event: HookEvent,
    current: tuple[str | None, str | None],
    expected: tuple[str, bool] | None,
) -> None:
    want = transition(event, Known(*current))
    got = None if want is None else (want["status"], want["explicit"])
    assert got == expected


def test_a_prompt_with_the_wake_prefix_is_not_by_the_user() -> None:
    wake = _event("TurnStart", prompt=launch_common.RESUME_WAKE)
    assert not _wake_rule(wake).by_user
    assert transition(_wake_rule(wake), Known("done", None)) is None
    user = _event("TurnStart", prompt="continue [hyperspace] work")
    assert _wake_rule(user).by_user
    assert _wake_rule(_event("Activity", prompt=launch_common.RESUME_WAKE)).by_user


def test_each_resume_message_has_the_wake_prefix() -> None:
    for text in (
        launch_common.RESUME_WAKE,
        launch_common.RESUME_WAITING,
        launch_common.RESUME_WORKING,
    ):
        assert text.startswith(launch_common.WAKE_PREFIX)
