"""The notice of the SessionStart hook of Claude Code. See "The teleport
notice" in the spec."""

from __future__ import annotations

import time
from typing import cast

from hyperspace_client import status
from hyperspace_client.builtin.claude_code.adapter import ClaudeCode
from hyperspace_client.harness_api import LocalSession
from hyperspace_client.notices import pending_restore_decision, resumed_key
from hyperspace_client.state import State
from hyperspace_protocol import StatusEvent


def session_start_notice(
    state: State,
    adapter: ClaudeCode,
    session: LocalSession,
    host: str,
    cwd: str | None,
    source: str | None,
    status_notices: bool = True,
) -> str:
    """The text for the SessionStart hook to print. Local state only. With
    no `status_notices`, the status notices stay pending and do not show."""
    pending = pending_restore_decision(state, session)
    if pending is not None:
        return pending["reason"]
    parts: list[str] = []
    arrival = state.take_arrival(session.harness, session.session_id)
    record = state.session(session.harness, session.session_id)
    if arrival is not None:
        parts.append(adapter.arrival_notice(arrival))
    elif (
        source == "resume"
        and cwd
        and record.workspace
        and record.workspace != cwd
        and record.transcript != str(session.transcript)
        and not adapter.returns_to(session.session_id, record.workspace, cwd)
    ):
        parts.append(adapter.move_notice(host, record.workspace, host, cwd))
    if source == "resume":
        state.put(resumed_key(session), str(time.time()))
    # A done notice tells the agent to stop its turn, but no turn runs at a
    # start. Keep it pending: the prompt that reopens the session drops it,
    # and a turn that continues after a compaction gets it at its next tool
    # call. Until then, tell the agent only of the mark.
    done = record.status
    if (
        status_notices
        and done is not None
        and done.get("status") == "done"
        and state.has_notice(session.harness, session.session_id, "status")
    ):
        parts.append(status.done_start_notice(cast(StatusEvent, done)))
    parts.extend(state.take_notices(session.harness, session.session_id, "status"))
    return "\n\n".join(parts)
