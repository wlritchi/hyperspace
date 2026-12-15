"""The one text of each agent skill of Hyperspace, with the words of the
harnesses. See "Integration" in the harness plugins spec.

A template is `skills/<name>/SKILL.md.in`. Its fields are:

- `{{ask_tools}}`: the question tool of each harness, for example
  "ask_x in Harness X, ask_y in Harness Y".
- `{{harness_names}}`: the names of the harnesses, for example "Harness X or
  Harness Y".
- `{{harness_choices}}`: the values of `--harness`, for example "x|y".
- `{{note:<key>}}`: the note `<key>` of each harness (`Vocabulary.skill_notes`),
  in the order of the harnesses. A note on a line of its own is a paragraph:
  if no harness gives it, the line and the empty line after it go away.

The skills name all harnesses, because one copy of a skill serves all
harnesses on a host. A paragraph with a field gets new line breaks at
`WIDTH` columns, as prettier makes them for the Markdown of this repository.
`python -m hyperspace_client.guidance <dir>` renders the skills into
`<dir>`, for example `plugin/hyperspace/skills`.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence
from pathlib import Path

from hyperspace_client import registry
from hyperspace_client.harness_api import Harness, Vocabulary

TEMPLATES = Path(__file__).parent / "skills"
SUFFIX = ".in"
WIDTH = 78
_FIELD = re.compile(r"\{\{([a-z_]+)(?::([a-z_]+))?\}\}")
# The start of a list item, or the indent of a paragraph in a list item.
_LEAD = re.compile(r"( *)(?:([-*]|\d+\.) )?")
_ITEM = re.compile(r" *(?:[-*]|\d+\.) ")


def skills() -> list[str]:
    """The names of the skills that have a template."""
    return sorted(p.parent.name for p in TEMPLATES.glob(f"*/SKILL.md{SUFFIX}"))


def _either(words: Sequence[str]) -> str:
    if len(words) <= 1:
        return "".join(words)
    return f"{', '.join(words[:-1])} or {words[-1]}"


def _words(text: str) -> list[str]:
    """The words of `text`. An inline code span is one word, also if it has
    spaces, because prettier does not break it."""
    out: list[str] = []
    for word in text.split():
        if out and out[-1].count("`") % 2 == 1:
            out[-1] += " " + word
        else:
            out.append(word)
    return out


def _fill(lines: list[str]) -> list[str]:
    """The paragraph `lines` with new line breaks at `WIDTH` columns."""
    lead = _LEAD.match(lines[0])
    assert lead is not None
    first = lead.group(0)
    indent = " " * len(first)
    out: list[str] = []
    line, empty = first, True
    for word in _words(" ".join(lines)[len(first) :]):
        if empty:
            line += word
        elif len(line) + 1 + len(word) > WIDTH:
            out.append(line)
            line = indent + word
        else:
            line += " " + word
        empty = False
    out.append(line)
    return out


def _paragraphs(lines: list[str], changed: set[int]) -> list[str]:
    """`lines` with each paragraph that has a changed line filled again."""
    out: list[str] = []
    i = 0
    while i < len(lines):
        end = i + 1
        if lines[i].strip() and not lines[i].startswith(("#", "```", "---")):
            while (
                end < len(lines)
                and lines[end].strip()
                and not _ITEM.match(lines[end])
                and not lines[end].startswith(("#", "```"))
            ):
                end += 1
        block = lines[i:end]
        if changed & set(range(i, end)):
            block = _fill(block)
        out += block
        i = end
    return out


def _notes(vocabularies: list[Vocabulary], key: str, joiner: str) -> str:
    found = [v.skill_notes.get(key, "") for v in vocabularies]
    return joiner.join(n for n in found if n)


def render(template: str, harnesses: Sequence[Harness]) -> str:
    """`template` with the words of `harnesses`. A harness with no
    vocabulary gets no words."""
    named = [(h, h.vocabulary) for h in harnesses if h.vocabulary is not None]
    vocabularies = [v for _, v in named]
    fields = {
        "ask_tools": ", ".join(f"{v.ask_tool} in {h.process_noun}" for h, v in named),
        "harness_names": _either([h.process_noun for h, _ in named]),
        "harness_choices": "|".join(h.name for h, _ in named),
    }

    def field(match: re.Match[str]) -> str:
        if match.group(1) == "note":
            return _notes(vocabularies, match.group(2) or "", "")
        return fields[match.group(1)]

    lines: list[str] = []
    changed: set[int] = set()
    skip_blank = False
    for line in template.splitlines():
        if skip_blank and not line.strip():
            skip_blank = False
            continue
        skip_blank = False
        whole = _FIELD.fullmatch(line)
        if whole is not None and whole.group(1) == "note":
            # A paragraph for each harness that gives the note.
            text = _notes(vocabularies, whole.group(2) or "", "\n\n")
            if not text:
                skip_blank = True
                continue
            for part in text.split("\n"):
                if part:
                    changed.add(len(lines))
                lines.append(part)
            continue
        if _FIELD.search(line):
            changed.add(len(lines))
            line = _FIELD.sub(field, line)
        lines.append(line)
    return "\n".join(_paragraphs(lines, changed)) + "\n"


def render_all(harnesses: Sequence[Harness]) -> dict[str, str]:
    """The text of each skill, by name."""
    return {
        name: render((TEMPLATES / name / f"SKILL.md{SUFFIX}").read_text(), harnesses)
        for name in skills()
    }


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m hyperspace_client.guidance <dir>", file=sys.stderr)
        return 2
    target = Path(argv[0])
    for name, text in render_all(registry.harnesses()).items():
        path = target / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
