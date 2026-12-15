"""The status of agy sessions: the translation of a hook into the event of
the one state machine (`status.transition`). See "Transitions" in the agy
plugin spec."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hyperspace_client import status
from hyperspace_client.builtin.agy.hooks import event_of
from hyperspace_client.harness_api import LocalSession
from hyperspace_client.status import Known


def agy_transition(
    event: str, payload: dict[str, Any], known: Known, user_prompt: bool
) -> dict[str, Any] | None:
    """The status write that an agy hook event causes, or None: the event
    of the hook in the one state machine. The `PreInvocation` event here is
    the first model call of a turn, and `user_prompt` tells if the user
    started the turn."""
    session = LocalSession("", "", Path())
    hook = event_of(event, payload, session, by_user=user_prompt)
    return None if hook is None else status.transition(hook, known)
