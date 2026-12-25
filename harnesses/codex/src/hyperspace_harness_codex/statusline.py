"""The Codex TUI reads a UI tree from a stdio MCP resource. The tool
advertises that resource to the picker. The model need not see or call it."""

from __future__ import annotations

import json
import sys
from pathlib import PurePath
from typing import Any

from hyperspace_client.harness_api import StatusLine, shorten

URI = "ui://hyperspace/statusline"
STATE = "com.openai/codex-statusline-state"
TOOL = {
    "name": "statusline",
    "title": "Hyperspace",
    "description": "Show the Hyperspace status of the displayed thread.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {
        "ui": {"visibility": ["app"]},
        "openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": URI}]},
    },
}


def _fields(state: dict[str, Any]) -> dict[str, tuple[object, str]]:
    """Use only the snapshot. A workspace can be on a different host."""
    thread = state.get("thread", {})
    model = thread.get("model", {})
    name = shorten(model.get("display_name"), 40)
    effort = shorten(model.get("reasoning_level"), 12)
    cwd = thread.get("workspace", {}).get("cwd")
    directory = PurePath(cwd).name if isinstance(cwd, str) else ""
    usage = thread.get("usage", {})
    context = usage.get("context", {})
    total = usage.get("total", {})
    fields: dict[str, tuple[object, str]] = {
        "model": (name, "status-model"),
        "model-with-reasoning": (f"{name} {effort}", "status-model"),
        "reasoning": (effort, "status-model"),
        "provider": (model.get("provider"), "status-model"),
        "current-dir": (directory, "status-path"),
        "thread-name": (thread.get("name"), "status-thread"),
        "thread-id": (thread.get("id"), "status-thread"),
        "permissions": (
            thread.get("permissions", {}).get("display_name"),
            "status-mode",
        ),
        "approval-mode": (thread.get("approval", {}).get("policy"), "status-mode"),
        "fast-mode": (model.get("service_tier_display_name"), "status-mode"),
        "profile": (state.get("config", {}).get("profile"), "status-mode"),
        "codex-version": (state.get("app", {}).get("cli_version"), "status-metadata"),
    }
    used = context.get("used_percentage")
    if isinstance(used, (int, float)):
        fields["context-remaining"] = (f"{100 - used:.0f}% left", "status-usage")
        fields["context-used"] = (f"{used:.0f}% used", "status-usage")
    for key, value, unit in (
        ("total-input-tokens", total.get("total_input_tokens"), "in"),
        ("total-output-tokens", total.get("output_tokens"), "out"),
        ("context-window-size", context.get("context_window_size"), "window"),
    ):
        if isinstance(value, int):
            fields[key] = (f"{value:,} {unit}", "status-usage")
    if total:
        # Codex counts uncached input and all output in this field.
        used_tokens = (
            total["total_input_tokens"]
            - total["cache_read_input_tokens"]
            + total["output_tokens"]
        )
        fields["used-tokens"] = (f"{used_tokens:,} used", "status-usage")
    cost = usage.get("cost", {})
    if (usd := cost.get("total_cost_usd")) is not None:
        fields["estimated-thread-cost"] = (f"${usd:.2f}", "status-usage")
    if (credits := cost.get("total_credits")) is not None:
        fields["thread-credits"] = (f"{credits:g} credits", "status-usage")
    for limits in state.get("account", {}).get("rate_limits", []):
        if limits.get("limit_id") != "codex":
            continue
        for window in (limits.get("primary_limit"), limits.get("secondary_limit")):
            if not window:
                continue
            left = max(0, 100 - window["used_percent"])
            if window.get("window_minutes") == 300:
                fields["five-hour-limit"] = (f"5h {left:.0f}% left", "status-limit")
            elif window.get("window_minutes") == 10080:
                fields["weekly-limit"] = (f"week {left:.0f}% left", "status-limit")
    return fields


def render(line: StatusLine, state: dict[str, Any]) -> dict[str, Any] | None:
    item = line.read(state.get("thread", {}).get("id"))
    children: list[Any] = []

    def add(text: str, color: str) -> None:
        if text:
            if children:
                children.append(" · ")
            children.append(
                {"type": "text", "props": {"color": color}, "children": [text]}
            )

    if item:
        add(item.label, item.color)
        if item.attention:
            add(item.attention, "red" if item.urgent else "yellow")
    fields = _fields(state)
    keys = state.get("config", {}).get("statusline_items", ["model", "current-dir"])
    for key in dict.fromkeys(keys):
        if key in fields:
            value, color = fields[key]
            add(shorten(value, 48), color)
    if item:
        add(item.note, item.color)
    if not children:
        return None
    # The snapshot has no terminal width. Let the TUI clamp the whole line
    # after layout. The status survives even when the last field does not.
    return {"type": "text", "props": {"maxLines": 1}, "children": children}


def _result(line: StatusLine, method: str, params: dict[str, Any]) -> dict[str, Any]:
    if method == "initialize":
        return {
            "protocolVersion": "2025-06-18",
            "serverInfo": {"name": "hyperspace-statusline", "version": "1"},
            "capabilities": {"resources": {}, "tools": {}},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call" and params.get("name") == "statusline":
        return {"content": [{"type": "text", "text": f"Status line resource: {URI}"}]}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    resource = {"uri": URI, "mimeType": "application/json"}
    if method == "resources/list":
        return {"resources": [{**resource, "name": "Hyperspace"}]}
    if method == "resources/read":
        if params.get("uri") != URI:
            raise ValueError
        state = params.get("_meta", {}).get(STATE, {})
        tree = render(line, state)
        return {
            "contents": [{**resource, "text": json.dumps(tree, ensure_ascii=False)}]
        }
    raise KeyError(method)


def serve(line: StatusLine) -> None:
    for message in sys.stdin:
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": None}
        try:
            request: dict[str, Any] = json.loads(message)
            if "id" not in request:
                continue
            reply["id"] = request["id"]
            reply["result"] = _result(
                line, request.get("method", ""), request.get("params", {})
            )
        except json.JSONDecodeError:
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except (AttributeError, TypeError, ValueError, OverflowError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        print(json.dumps(reply), flush=True)
