"""The text of Claude Code transcripts for the transcript search: the
prompts, the text blocks of the agent and its tool calls. Records of side
chains, meta records, compaction summaries, tool results and thinking blocks
give no passages."""

from __future__ import annotations

from typing import TYPE_CHECKING

from hyperspace_client.builtin.claude_code.adapter import (
    TRANSCRIPT,
    _blocks,
    _is_assistant,
    _parse,
    _text,
    _tool_line,
    is_prompt,
)
from hyperspace_client.harness_api import HarnessContext, make_passage, record_lines

if TYPE_CHECKING:
    from hyperspace_protocol import Passage

EXTRACTOR = "claude-code/1"


def passages(data: bytes) -> list[Passage]:
    out: list[Passage | None] = []
    for start, end, line in record_lines(data):
        record = _parse(line)
        if record is None:
            continue
        if is_prompt(record):
            out.append(make_passage(start, end, "user", _text(record)))
        elif _is_assistant(record):
            out.append(make_passage(start, end, "agent", _text(record)))
            for block in _blocks(record):
                if block.get("type") == "tool_use":
                    call = _tool_line(block).strip().removeprefix("[tool] ")
                    out.append(make_passage(start, end, "tool", call))
    return [p for p in out if p is not None]


class Search:
    extractor = EXTRACTOR

    def __init__(self, hctx: HarnessContext) -> None:
        pass

    def indexed(self, rel_path: str) -> bool:
        return rel_path == TRANSCRIPT

    def passages(self, data: bytes) -> list[Passage]:
        return passages(data)
