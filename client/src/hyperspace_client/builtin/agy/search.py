"""The text of agy logs for the transcript search: the prompts, the
responses of the agent and its tool calls. Thinking, system messages and
the output of tools give no passages."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from hyperspace_client.builtin.agy.adapter import (
    _PROMPT,
    _RESPONSE,
    LOG,
    _prompt_text,
)
from hyperspace_client.harness_api import HarnessContext, make_passage, record_lines

if TYPE_CHECKING:
    from hyperspace_protocol import Passage

EXTRACTOR = "agy/1"
# The most characters of the arguments of a tool call.
_TOOL_SUMMARY = 200


def _tool_call(call: dict[str, Any]) -> str:
    args: Any = call.get("args")
    values: list[str] = []
    if isinstance(args, dict):
        fields: dict[str, Any] = args  # pyright: ignore[reportUnknownVariableType]
        values = [str(v) for v in fields.values() if isinstance(v, str | int)]
    summary = " ".join(" ".join(values).split())
    if len(summary) > _TOOL_SUMMARY:
        summary = summary[: _TOOL_SUMMARY - 1] + "…"
    return f"{call.get('name', '?')} {summary}"


def passages(data: bytes) -> list[Passage]:
    out: list[Passage | None] = []
    for start, end, line in record_lines(data):
        try:
            step: Any = json.loads(line)
        except ValueError:
            continue
        if not isinstance(step, dict):
            continue
        record: dict[str, Any] = step  # pyright: ignore[reportUnknownVariableType]
        kind = record.get("type")
        if kind == _PROMPT:
            out.append(make_passage(start, end, "user", _prompt_text(record)))
        elif kind == _RESPONSE:
            content = record.get("content")
            if isinstance(content, str):
                out.append(make_passage(start, end, "agent", content))
            calls: Any = record.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:  # pyright: ignore[reportUnknownVariableType]
                    if isinstance(call, dict):
                        text = _tool_call(call)  # pyright: ignore[reportUnknownArgumentType]
                        out.append(make_passage(start, end, "tool", text))
    return [p for p in out if p is not None]


class Search:
    extractor = EXTRACTOR

    def __init__(self, hctx: HarnessContext) -> None:
        pass

    def indexed(self, rel_path: str) -> bool:
        return rel_path == LOG

    def passages(self, data: bytes) -> list[Passage]:
        return passages(data)
