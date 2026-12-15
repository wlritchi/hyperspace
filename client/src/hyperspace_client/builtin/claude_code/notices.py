"""The notice of the SessionStart hook of Claude Code. See "The teleport
notice" in the spec."""

from __future__ import annotations

from hyperspace_client.builtin.claude_code.adapter import ClaudeCode
from hyperspace_client.builtin.claude_code.hooks import place_notice
from hyperspace_client.harness_api import LocalSession
from hyperspace_client.hook_core import start_notices
from hyperspace_client.state import State


def session_start_notice(
    state: State,
    adapter: ClaudeCode,
    session: LocalSession,
    host: str,
    cwd: str | None,
    source: str | None,
    status_notices: bool = True,
) -> str:
    """The text of the notices of the SessionStart hook. Local state only.
    With no `status_notices`, the status notices stay pending and do not
    show."""

    def place() -> str | None:
        return place_notice(state, adapter, session, host, cwd, source)

    parts = start_notices(state, session, source, status_notices, place)
    return "\n\n".join(parts)
