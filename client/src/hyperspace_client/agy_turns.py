"""The turn record of an agy session: what the hooks saw of its turns, for
the idle stop of the launcher. See "Idle stop and close" in the agy plugin
spec.

The hooks write the record at the start of a turn, at an `ask_question`, and
at `Stop`. agy has no hook at the end of a process, so the record names the
agy process (its pid and start time). A record of another process does not
count.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from hyperspace_client.state import State

_KEY = "agy-turn:{}"


@dataclass
class Turn:
    pid: int
    # The start time of the process (see `process_start`).
    start: str
    running: bool = False
    # The end of the last turn, in seconds since the epoch.
    ended: float | None = None
    # `fullyIdle` of the last `Stop`: False while a background task or a
    # subagent runs.
    fully_idle: bool = True
    # When the open question showed, or None.
    asked: float | None = None

    def of(self, pid: int, start: str) -> bool:
        return self.pid == pid and self.start == start


def load(state: State, session_id: str) -> Turn | None:
    raw = state.get(_KEY.format(session_id))
    if not raw:
        return None
    try:
        body = json.loads(raw)
        return Turn(
            pid=int(body["pid"]),
            start=str(body["start"]),
            running=bool(body.get("running")),
            ended=_float(body.get("ended")),
            fully_idle=body.get("fully_idle") is not False,
            asked=_float(body.get("asked")),
        )
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def save(state: State, session_id: str, turn: Turn) -> None:
    state.put(_KEY.format(session_id), json.dumps(asdict(turn)))


def _float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)
