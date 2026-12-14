"""The status transitions of agy hooks. See "Transitions" in the agy
plugin spec."""

from __future__ import annotations

from typing import Any

from hyperspace_client.builtin.agy.adapter import HARNESS as AGY
from hyperspace_client.state import State
from hyperspace_client.status import Known, apply_want, known_of, make_want


def agy_transition(
    event: str, payload: dict[str, Any], known: Known, user_prompt: bool
) -> dict[str, Any] | None:
    """The status write that an agy hook event causes, or None. The
    `PreInvocation` event here is the first model call of a turn, and
    `user_prompt` tells if the user started the turn. See "Transitions" in
    the agy plugin spec."""
    current = known.status
    if event == "PreInvocation":
        if current == "done":
            if not user_prompt:
                # A task, a subagent or a message does not reopen it.
                return None
            return make_want(
                "working",
                note="reopened by a prompt",
                explicit=True,
                source_kind="user",
            )
        return None if current == "working" else make_want("working")
    if current == "done":
        return None
    if event == "PreToolUse":
        return make_want("ready", reason="asked")
    if event == "PostToolUse":
        if current == "ready" and known.reason == "asked":
            return make_want("working")
        return None
    if event == "Stop":
        if known.declared is not None:
            return None if known.explicit else {**known.declared}
        if payload.get("fullyIdle") is False:
            return make_want("waiting", wake="local", excerpt=True)
        return make_want("ready", reason="idle", excerpt=True)
    return None


def on_agy_hook(
    state: State,
    session_id: str,
    event: str,
    payload: dict[str, Any],
    user_prompt: bool = False,
) -> None:
    """Queue the status write that an agy hook event causes."""
    queued = state.wanted_status(AGY, session_id)
    record = state.session(AGY, session_id)
    want = agy_transition(event, payload, known_of(record, queued), user_prompt)
    apply_want(
        state,
        record,
        queued,
        want,
        turn_edge=event in ("Stop", "PreInvocation"),
        prompt=event == "PreInvocation" and user_prompt,
    )
