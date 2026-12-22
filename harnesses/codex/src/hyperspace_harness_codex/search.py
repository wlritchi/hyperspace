"""The text of Codex rollouts for the transcript search: the messages of the
user and of the agent, and the tool calls. Reasoning and the output of tools
give no passages."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from hyperspace_client.harness_api import HarnessContext, make_passage, record_lines
from hyperspace_harness_codex import rollout
from hyperspace_harness_codex.files import LOGS

if TYPE_CHECKING:
    from hyperspace_protocol import Passage

EXTRACTOR = "codex/1"
# The most characters of the input of a tool call.
_TOOL_SUMMARY = 200
_CALLS = {"function_call": "arguments", "custom_tool_call": "input"}


def _tool_call(record: dict[str, Any]) -> str | None:
    if record.get("type") != "response_item":
        return None
    body = rollout.payload(record)
    field = _CALLS.get(str(body.get("type")))
    if field is None:
        return None
    raw = body.get(field)
    summary = " ".join(raw.split()) if isinstance(raw, str) else ""
    if len(summary) > _TOOL_SUMMARY:
        summary = summary[: _TOOL_SUMMARY - 1] + "…"
    return f"{body.get('name', '?')} {summary}"


def passages(data: bytes) -> list[Passage]:
    out: list[Passage | None] = []
    for start, end, line in record_lines(data):
        try:
            value: Any = json.loads(line)
        except ValueError:
            continue
        if not isinstance(value, dict):
            continue
        record = cast(dict[str, Any], value)
        found = rollout.message(record)
        if found is not None:
            role = "user" if found.role == "user" else "agent"
            out.append(make_passage(start, end, role, found.text))
            continue
        call = _tool_call(record)
        if call is not None:
            out.append(make_passage(start, end, "tool", call))
    return [p for p in out if p is not None]


class Search:
    extractor = EXTRACTOR

    def __init__(self, hctx: HarnessContext) -> None:
        pass

    def indexed(self, rel_path: str) -> bool:
        return rel_path.startswith(f"{LOGS}/")

    def passages(self, data: bytes) -> list[Passage]:
        return passages(data)
