"""The hooks of the agy plugin: the translation of their payloads into the
events of the hook vocabulary, and of the core's reply into the output that
agy reads. See "Hook actions" in the agy plugin spec, and "Hook events" in
the harness plugins spec.

The plugin's hook script forwards each hook to `hyperspace hook --harness
agy`, with the hook's JSON on stdin. `hook_core` does the work of each
event.

| Hook                        | Event                                      |
| --------------------------- | ------------------------------------------ |
| SessionStart                | SessionStart (a new conversation)          |
| PreInvocation, a turn start | TurnStart; `resumed` at the first turn of the agy process, which runs no SessionStart at a resume (P-2) |
| PreInvocation, other calls  | Notices (the script runs the CLI only if a notice waits) |
| PreToolUse, ask_question    | AskStart                                   |
| PostToolUse, ask_question   | AskEnd                                     |
| Stop                        | TurnEnd; pending if agy is not fully idle  |

Only the hooks of the root conversation act. agy runs hooks synchronously,
so the slow work runs in detached processes. The work that only agy has is
in `Hooks.extra`: the record of the turn, for the idle stop of the driver,
and the mark of the agy process that got the brief. The output of each event
is JSON for agy, or "" when the hook script must print its own fallback.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from hyperspace_client import hook_core, launch_common
from hyperspace_client.builtin.agy import turns as agy_turns
from hyperspace_client.builtin.agy.adapter import ASK_TOOL, Agy
from hyperspace_client.config import Config
from hyperspace_client.harness_api import (
    HarnessContext,
    HarnessProcess,
    HookEvent,
    HookKit,
    LocalSession,
    Reply,
)
from hyperspace_client.launch_common import process_start
from hyperspace_client.state import State

if TYPE_CHECKING:
    from hyperspace_client.harness_api import Harness

log = logging.getLogger("hyperspace")

EVENTS = frozenset(
    {"SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"}
)
# The kv key of the agy process that got the brief of a session.
_BRIEFED = "agy-brief:{}"
# The parts of `<data>/brain/<id>/.system_generated/logs/transcript_full.jsonl`
# under the data directory.
_LOG_DEPTH = 5


def _str(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def _int(payload: dict[str, Any], key: str) -> int:
    """An integer field. protojson can leave out a field whose value is 0."""
    value = payload.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _inject(texts: list[str]) -> str:
    texts = [t for t in texts if t]
    if not texts:
        return ""
    step = {"systemMessage": {"systemMessage": "\n\n".join(texts)}}
    return json.dumps({"injectSteps": [step]})


def _block(reason: str) -> str:
    """Stop the turn before the model call, and show the reason (P-6)."""
    step = {"errorMessage": {"userMessage": reason}}
    return json.dumps({"injectSteps": [step], "terminationBehavior": "terminate"})


def _session(payload: dict[str, Any]) -> tuple[Agy, LocalSession] | None:
    """The session of a hook of a root conversation, with an adapter for
    the data directory of its log. A subagent's hooks act on nothing."""
    sid = _str(payload, "conversationId")
    transcript = _str(payload, "transcriptPath")
    if sid is None or transcript is None or sid != _str(payload, "rootConversationId"):
        return None
    path = Path(transcript)
    if len(path.parts) <= _LOG_DEPTH:
        return None
    adapter = Agy(data_dir=path.parents[_LOG_DEPTH - 1])
    session = adapter.session_for_transcript(path)
    if session is None or session.session_id != sid:
        return None
    return adapter, session


def _parent(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat[stat.rfind(")") + 2 :].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def agy_process(adapter: Agy, session_id: str) -> int:
    """The pid of the agy process of the hook. agy is an ancestor, but not
    always the parent: a shell runs the hook script, and the script runs the
    CLI. On Linux, it is the ancestor that holds the presence lock of the
    conversation (G-4), as the driver sees it. Else the parent."""
    holders = {pid for pid, held in adapter.holders().items() if session_id in held}
    pid: int | None = os.getppid()
    seen: set[int] = set()
    while holders and pid is not None and pid > 1 and pid not in seen:
        if pid in holders:
            return pid
        seen.add(pid)
        pid = _parent(pid)
    return os.getppid()


def event_of(
    name: str,
    payload: dict[str, Any],
    session: LocalSession,
    *,
    by_user: bool = False,
    resumed: bool = False,
    process: HarnessProcess | None = None,
) -> HookEvent | None:
    """The event of the agy hook `name` with `payload`, or None. The
    PreInvocation here is the first model call of a turn, and `by_user`
    tells if the user started the turn. See "Transitions" in the agy plugin
    spec."""
    cwd = _str(payload, "cwd")
    if name == "SessionStart":
        return HookEvent(
            "SessionStart", name, session, cwd, source="startup", process=process
        )
    if name == "PreInvocation":
        return HookEvent(
            "TurnStart",
            name,
            session,
            cwd,
            by_user=by_user,
            resumed=resumed,
            process=process,
        )
    if name == "PreToolUse":
        ask: Literal["question"] = "question"
        return HookEvent(
            "AskStart", name, session, cwd, tool=ASK_TOOL, ask=ask, process=process
        )
    if name == "PostToolUse":
        return HookEvent("AskEnd", name, session, cwd, tool=ASK_TOOL, process=process)
    if name == "Stop":
        pending = payload.get("fullyIdle") is False
        return HookEvent(
            "TurnEnd", name, session, cwd, pending=pending, process=process
        )
    return None


def _key(process: HarnessProcess) -> str:
    return f"{process.pid}:{process.started}"


class Hooks:
    """The `hooks` part of agy."""

    resume_event: Literal["SessionStart", "TurnStart"] = "TurnStart"
    # The adapter finds the workspace of a conversation itself.
    sync_cwd = False

    def __init__(self, hctx: HarnessContext) -> None:
        self.cfg = hctx.config

    def translate(
        self, payload: dict[str, Any], env: Mapping[str, str], notices: bool
    ) -> list[HookEvent]:
        name = _str(payload, "hookEventName")
        if name not in EVENTS:
            return []
        found = _session(payload)
        if found is None:
            return []
        adapter, session = found
        if name in ("PreToolUse", "PostToolUse"):
            call = payload.get("toolCall")
            if not isinstance(call, dict) or call.get("name") != ASK_TOOL:  # pyright: ignore[reportUnknownMemberType]
                return []
        pid = agy_process(adapter, session.session_id)
        process = HarnessProcess(pid, process_start(pid))
        if name == "PreInvocation" and _int(payload, "invocationNum") != 0:
            return [HookEvent("Notices", name, session)]
        resumed = False
        by_user = False
        if name == "PreInvocation":
            state = State(self.cfg.state_dir)
            try:
                briefed = state.get(_BRIEFED.format(session.session_id))
            finally:
                state.close()
            # The first turn of this agy process: agy runs no SessionStart at
            # a resume (P-2).
            resumed = briefed != _key(process)
            by_user = adapter.user_prompt_at(
                session.transcript, _int(payload, "initialNumSteps") - 1
            )
        event = event_of(
            name, payload, session, by_user=by_user, resumed=resumed, process=process
        )
        return [event] if event is not None else []

    def render(self, event: HookEvent, reply: Reply) -> str:
        if reply.block is not None:
            return _block(reply.block)
        return _inject(list(reply.context))

    def extra(
        self,
        events: list[HookEvent],
        reply: Reply,
        payload: dict[str, Any],
        kit: HookKit,
    ) -> Reply | None:
        for event in events:
            process = event.process
            # The mark stays also after a block, so that the next turn of
            # this process does not check the lease again.
            briefed = event.kind == "SessionStart" or event.resumed
            if briefed and process is not None:
                key = _BRIEFED.format(event.session.session_id)
                kit.state.put(key, _key(process))
            if reply.block is not None or event.kind == "Notices":
                continue
            if event.kind == "TurnStart":
                _turn(kit.state, event, running=True, asked=None)
            elif event.kind == "AskStart":
                _turn(kit.state, event, asked=time.time())
            elif event.kind == "AskEnd":
                _turn(kit.state, event, asked=None)
            elif event.kind == "TurnEnd":
                _turn(
                    kit.state,
                    event,
                    running=False,
                    ended=time.time(),
                    fully_idle=not event.pending,
                    asked=None,
                )
        return None

    def start_notice(self, event: HookEvent, state: State, host: str) -> str | None:
        return None


def _turn(state: State, event: HookEvent, **changes: Any) -> None:
    """Change the record of the turn of the agy process, for the idle stop
    of the driver."""
    sid = event.session.session_id
    process = event.process
    if process is None:
        return
    turn = agy_turns.load(state, sid)
    if turn is None or not turn.of(process.pid, process.started):
        turn = agy_turns.Turn(process.pid, process.started)
    for key, value in changes.items():
        setattr(turn, key, value)
    agy_turns.save(state, sid, turn)


def handle(
    payload: dict[str, Any],
    cfg: Config,
    start: launch_common.Detach = launch_common.detach,
) -> str:
    """Act on one agy hook call. Return the text for the hook's stdout."""
    return hook_core.handle(_harness(), payload, cfg, start=start)


def _harness() -> Harness:
    # A local import: the plugin module imports this module.
    from hyperspace_client.builtin.agy.plugin import HARNESS

    return HARNESS
