"""The `hooks` part of the Codex plugin: the translation of the hook
payloads of Codex into events, and of the replies of the core into hook
output. See "Hook events" and "Hooks" in "The Codex plugin" of the harness
plugins spec.

Codex runs the hooks in the daemon, also for a turn with no TUI (X-16). In
each payload, `session_id` is the root thread of the session, `agent_id` the
thread of a subagent, and `transcript_path` the rollout of the thread that
runs the hook. The plugin takes the thread from the rollout's name.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from hyperspace_client.harness_api import (
    HarnessContext,
    HookEvent,
    HookKit,
    LocalSession,
    Reply,
)
from hyperspace_harness_codex import rollout
from hyperspace_harness_codex.files import NAME

if TYPE_CHECKING:
    from hyperspace_client.state import State

# The question tool of the agent.
ASK_TOOL = "request_user_input"
# The events whose output can give the agent context. The others ignore it.
_CONTEXT = frozenset({"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse"})
# The start of each prompt that the subspace plugin for Codex gives a thread
# through the daemon: agent messages, PR events and callbacks. Such a prompt
# runs UserPromptSubmit as a prompt of the user does. A person seldom types
# "subspace " but can, so the check uses the full marker.
SUBSPACE_PREFIX = "subspace delivery: "


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _delivery(prompt: str | None) -> bool:
    """True if `prompt` is a delivery of the subspace plugin and not a
    prompt of the user."""
    return prompt is not None and prompt.startswith(SUBSPACE_PREFIX)


def _session(path: str | None) -> LocalSession | None:
    """The session of the rollout at `path`."""
    if path is None:
        return None
    parsed = rollout.parse_name(Path(path).name)
    if parsed is None:
        return None
    return LocalSession(NAME, parsed.thread, Path(path))


class Hooks:
    resume_event: Literal["SessionStart", "TurnStart"] = "SessionStart"
    sync_cwd = True

    def __init__(self, hctx: HarnessContext) -> None:
        pass

    def translate(
        self, payload: dict[str, Any], env: Mapping[str, str], notices: bool
    ) -> list[HookEvent]:
        name = _text(payload.get("hook_event_name"))
        if name is None:
            return []
        if name == "SubagentStop":
            # `transcript_path` is the parent's rollout here.
            session = _session(_text(payload.get("agent_transcript_path")))
        else:
            session = _session(_text(payload.get("transcript_path")))
        if session is None:
            # A thread with no rollout has nothing to back up.
            return []
        cwd = _text(payload.get("cwd"))
        subagent = payload.get("agent_id") is not None

        def event(kind: Any, **fields: Any) -> HookEvent:
            return HookEvent(kind, name, session, cwd=cwd, subagent=subagent, **fields)

        if name == "SessionStart":
            return [event("SessionStart", source=_text(payload.get("source")))]
        if name == "UserPromptSubmit":
            prompt = _text(payload.get("prompt"))
            return [event("TurnStart", prompt=prompt, by_user=not _delivery(prompt))]
        if name == "PreToolUse":
            tool = _text(payload.get("tool_name"))
            first = (
                event("AskStart", tool=tool, ask="question")
                if tool == ASK_TOOL
                else event("Activity", tool=tool)
            )
            # The pending notices reach the agent before the tool runs.
            return [first, event("Notices")]
        if name == "PermissionRequest":
            tool = _text(payload.get("tool_name"))
            return [event("AskStart", tool=tool, ask="permission")]
        if name == "PostToolUse":
            # The tool runs after the answer to a permission request, so
            # each PostToolUse ends an ask (see "Hook events").
            return [event("AskEnd")]
        if name in ("Stop", "Interrupt"):
            # An interrupted turn runs Interrupt, not Stop.
            return [event("TurnEnd")]
        if name in ("PreCompact", "PostCompact"):
            return [event("Compact", phase="pre" if name == "PreCompact" else "post")]
        if name in ("SubagentStart", "SubagentStop"):
            kind = "ChildStart" if name == "SubagentStart" else "ChildEnd"
            child = _text(payload.get("agent_id")) or session.session_id
            return [event(kind, child_id=child)]
        if name == "SessionEnd":
            return [event("SessionEnd", reason=_text(payload.get("reason")))]
        return []

    def render(self, event: HookEvent, reply: Reply) -> str:
        if reply.block is not None and event.name == "UserPromptSubmit":
            return json.dumps({"decision": "block", "reason": reply.block})
        text = "\n\n".join(t for t in reply.context if t)
        if not text or event.name not in _CONTEXT:
            return ""
        return json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": event.name,
                    "additionalContext": text,
                }
            }
        )

    def extra(
        self,
        events: list[HookEvent],
        reply: Reply,
        payload: dict[str, Any],
        kit: HookKit,
    ) -> Reply | None:
        return None

    def start_notice(self, event: HookEvent, state: State, host: str) -> str | None:
        return None
