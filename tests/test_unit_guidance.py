# vim: filetype=python
"""The one text of each skill, with the words of the harnesses. See
"Integration" in the harness plugins spec."""

from pathlib import Path

import pytest

from hyperspace_client import guidance
from hyperspace_client.builtin.agy.plugin import HARNESS as AGY
from hyperspace_client.builtin.claude_code.plugin import HARNESS as CLAUDE_CODE
from hyperspace_client.harness_api import API_VERSION, Harness, Vocabulary

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / "plugin" / "hyperspace" / "skills"
BUILTIN = [CLAUDE_CODE, AGY]


def test_each_shared_skill_has_a_template() -> None:
    shared = sorted(p.parent.name for p in SKILLS.glob("*/SKILL.md"))
    assert guidance.skills() == shared


def test_builtin_followups_keep_the_stdin_example() -> None:
    text = guidance.render_all(BUILTIN)["followups"]
    assert "--stdin <<'EOF'" in text
    assert "BypassSandbox: true" in text
    assert "--brief-file" not in text
    assert "sandbox_permissions" not in text


@pytest.mark.parametrize("name", guidance.skills())
def test_the_skills_of_the_plugin_are_the_templates_with_the_builtin_words(
    name: str,
) -> None:
    """The skills in `plugin/hyperspace/skills` are the templates rendered
    with the built-in words. After a change of a template or a vocabulary,
    run
    `python -m hyperspace_client.guidance plugin/hyperspace/skills`."""
    expected = (SKILLS / name / "SKILL.md").read_text()
    assert guidance.render_all(BUILTIN)[name] == expected


def _harness(name: str, noun: str, vocabulary: Vocabulary | None) -> Harness:
    return Harness(
        api_version=API_VERSION,
        name=name,
        display_name=f"The {noun}",
        noun=noun,
        files=lambda hctx: None,  # pyright: ignore[reportArgumentType]
        vocabulary=vocabulary,
    )


X = _harness(
    "x",
    "X",
    Vocabulary("ask_x", "load", "x", skill_notes={"tip": "In X, do this."}),
)
Y = _harness("y", "Y", Vocabulary("ask_y", "read", "y"))
Z = _harness(
    "z",
    "Z",
    Vocabulary("ask_z", "read", "z", skill_notes={"tip": "In Z, do that."}),
)
NONE = _harness("n", "N", None)

TEMPLATE = """\
---
name: t
---

- Ask with a question tool ({{ask_tools}}), and use one of {{harness_names}}
  (`--harness <{{harness_choices}}>`) when you need it{{note:inline}}.

{{note:tip}}

The end.
"""


def test_the_fields_take_the_words_of_each_harness() -> None:
    text = guidance.render(TEMPLATE, [X, Y, Z, NONE])
    assert text == (
        "---\n"
        "name: t\n"
        "---\n"
        "\n"
        "- Ask with a question tool (ask_x in X, ask_y in Y, ask_z in Z), and use one\n"
        "  of X, Y or Z (`--harness <x|y|z>`) when you need it.\n"
        "\n"
        "In X, do this.\n"
        "\n"
        "In Z, do that.\n"
        "\n"
        "The end.\n"
    )


def test_a_note_that_no_harness_gives_leaves_no_paragraph() -> None:
    text = guidance.render(TEMPLATE, [Y])
    assert "{{" not in text
    assert text.endswith("when you need it.\n\nThe end.\n")
    assert "(ask_y in Y)" in text
