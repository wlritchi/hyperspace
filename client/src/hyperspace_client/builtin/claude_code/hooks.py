"""The hooks of Claude Code: the translation of their payloads into the
events of the hook vocabulary, and of the core's reply into the output that
Claude Code reads. See "Hook events" in the harness plugins spec, and
"Plugin" in the spec.

The plugin forwards every hook to `hyperspace hook`, with the hook's JSON on
stdin, so all hook behavior is in the client and the plugin never changes
with the client. `hook_core` does the work of each event.

| Hook                            | Event                                    |
| ------------------------------- | ---------------------------------------- |
| SessionStart                    | SessionStart                             |
| UserPromptSubmit                | TurnStart; not by the user for a channel event or a task notification |
| PreToolUse                      | AskStart for AskUserQuestion, else Activity |
| PostToolUse, PostToolUseFailure | AskEnd                                   |
| Notification                    | AskStart for a permission prompt, else Other |
| Stop                            | TurnEnd; pending while background tasks run |
| SubagentStop                    | ChildEnd                                 |
| PreCompact, PostCompact         | Compact                                  |
| SessionEnd                      | SessionEnd                               |
| `--notices` (PostToolUse)       | Notices                                  |

The work that only Claude Code has is in `Hooks.extra`: the records of the
crons and wakeups of the process, and at SessionEnd the close of a `done`
background job.

In a background job whose session is not known (`ClaudeCode.resolve`), or
whose session has no transcript on this host, the events are not `known`:
the core writes no status and shows no status notice. The checkpoint, the
lease notices and the restore and resume checks use the session of the
payload.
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
from hyperspace_client.builtin.claude_code.adapter import (
    ClaudeCode,
    event_prompt,
    stale_timers,
    timer_change,
)
from hyperspace_client.config import Config
from hyperspace_client.harness_api import (
    HarnessContext,
    HookEvent,
    HookKind,
    HookKit,
    LaunchLinks,
    LocalSession,
    Reply,
)
from hyperspace_client.state import State

if TYPE_CHECKING:
    from hyperspace_client.harness_api import Harness

log = logging.getLogger("hyperspace")

CHECKPOINT_EVENTS = frozenset(
    {
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "SubagentStop",
        "PreCompact",
        "PostCompact",
        "Stop",
        "SessionEnd",
        "Notification",
    }
)
_ASK_TOOL = "AskUserQuestion"
_PERMISSION_PROMPT = "permission_prompt"
# The hooks whose payloads can change the records of the timers.
_TIMER_EVENTS = frozenset({"PostToolUse", "Stop", "SessionStart", "SessionEnd"})


def _str(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def event_of(
    name: str,
    payload: dict[str, Any],
    session: LocalSession,
    *,
    known: bool = True,
    pending: bool = False,
    launch: LaunchLinks | None = None,
) -> HookEvent:
    """The event of the Claude Code hook `name` with `payload`. `pending` is
    True for a Stop while background tasks run.

    Assumptions about Claude Code that need a live check are in this
    function only: a turn that a cron starts fires UserPromptSubmit or at
    least PreToolUse; a permission prompt fires Notification with
    `notification_type` "permission_prompt"; AskUserQuestion fires
    PreToolUse, and PostToolUse after the user answers; a channel event or a
    task notification fires UserPromptSubmit with the event as the prompt,
    also when it is added to a turn that runs."""
    kind: HookKind = "Other"
    tool = _str(payload, "tool_name")
    ask: Literal["question", "permission"] | None = None
    phase: Literal["pre", "post"] | None = None
    if name == "SessionStart":
        kind = "SessionStart"
    elif name == "UserPromptSubmit":
        kind = "TurnStart"
    elif name == "PreToolUse":
        if tool == _ASK_TOOL:
            kind, ask = "AskStart", "question"
        else:
            kind = "Activity"
    elif name in ("PostToolUse", "PostToolUseFailure"):
        # A permission prompt has no end event: the tool runs after the
        # answer.
        kind = "AskEnd"
    elif name == "Notification":
        if payload.get("notification_type") == _PERMISSION_PROMPT:
            kind, ask = "AskStart", "permission"
    elif name == "Stop":
        kind = "TurnEnd"
    elif name == "SubagentStop":
        kind = "ChildEnd"
    elif name in ("PreCompact", "PostCompact"):
        kind, phase = "Compact", "pre" if name == "PreCompact" else "post"
    elif name == "SessionEnd":
        kind = "SessionEnd"
    prompt = payload.get("prompt")
    agent = _str(payload, "agent_id")
    return HookEvent(
        kind,
        name,
        session,
        cwd=_str(payload, "cwd"),
        subagent=agent is not None and kind != "ChildEnd",
        known=known,
        source=_str(payload, "source"),
        launch=launch,
        # A message or a task notification is not a prompt of the user.
        by_user=not event_prompt(prompt),
        prompt=prompt if isinstance(prompt, str) else None,
        tool=tool,
        ask=ask,
        pending=pending,
        phase=phase,
        child_id=agent if kind == "ChildEnd" else None,
        reason=_str(payload, "reason"),
    )


class Hooks:
    """The `hooks` part of Claude Code."""

    resume_event: Literal["SessionStart", "TurnStart"] = "SessionStart"
    sync_cwd = True

    def __init__(self, hctx: HarnessContext) -> None:
        self.cfg = hctx.config
        self.adapter = ClaudeCode()

    def translate(
        self, payload: dict[str, Any], env: Mapping[str, str], notices: bool
    ) -> list[HookEvent]:
        name = _str(payload, "hook_event_name")
        transcript = _str(payload, "transcript_path")
        if notices:
            if payload.get("agent_id"):
                # The context goes to the subagent. Keep the notices for the
                # main agent's next tool call or prompt.
                return []
            name = name or "PostToolUse"
        elif name is None or (name != "SessionStart" and name not in CHECKPOINT_EVENTS):
            return []
        if transcript is None:
            return []
        session = self.adapter.session_for_transcript(Path(transcript))
        if session is None:
            return []
        resolved = _resolve(self.cfg, self.adapter, session, env)
        known = resolved is not None
        session = resolved or session
        if notices:
            return [HookEvent("Notices", name, session, known=known)]
        if not known:
            log.info(
                "%s: no status: the job's session is not known", session.session_id
            )
        launch = None
        if name == "SessionStart":
            marker = self.adapter.launch_marker(
                _str(payload, "source"), env, session.session_id
            )
            launch = LaunchLinks(*marker) if marker else None
        pending = name == "Stop" and known and self.adapter.in_flight() > 0
        event = event_of(
            name, payload, session, known=known, pending=pending, launch=launch
        )
        return [event]

    def render(self, event: HookEvent, reply: Reply) -> str:
        if reply.block is not None:
            return json.dumps({"decision": "block", "reason": reply.block})
        if event.kind == "Notices":
            if not reply.context:
                return ""
            output = {
                "hookSpecificOutput": {
                    "hookEventName": event.name,
                    "additionalContext": "\n\n".join(reply.context),
                }
            }
            return json.dumps(output)
        return "\n\n".join(t for t in reply.context if t)

    def extra(
        self,
        events: list[HookEvent],
        reply: Reply,
        payload: dict[str, Any],
        kit: HookKit,
    ) -> Reply | None:
        for event in events:
            if event.kind == "Notices":
                continue
            if event.name in _TIMER_EVENTS:
                _record_timers(kit.state, event, payload)
            if event.kind == "SessionEnd":
                _close_if_done(kit.state, self.adapter, kit.start)
        return None

    def start_notice(self, event: HookEvent, state: State, host: str) -> str | None:
        return place_notice(
            state, self.adapter, event.session, host, event.cwd, event.source
        )


def place_notice(
    state: State,
    adapter: ClaudeCode,
    session: LocalSession,
    host: str,
    cwd: str | None,
    source: str | None,
) -> str | None:
    """The notice at a SessionStart for a session that arrived from a
    teleport, or that resumed in a different place with no teleport."""
    arrival = state.take_arrival(session.harness, session.session_id)
    if arrival is not None:
        return adapter.arrival_notice(arrival)
    record = state.session(session.harness, session.session_id)
    if (
        source == "resume"
        and cwd
        and record.workspace
        and record.workspace != cwd
        and record.transcript != str(session.transcript)
        and not adapter.returns_to(session.session_id, record.workspace, cwd)
    ):
        return adapter.move_notice(host, record.workspace, host, cwd)
    return None


def handle(
    payload: dict[str, Any],
    cfg: Config,
    start: launch_common.Detach = launch_common.detach,
) -> str:
    """Act on one hook call. Return the text for the hook's stdout."""
    return hook_core.handle(_harness(), payload, cfg, start=start)


def notices(payload: dict[str, Any], cfg: Config) -> str:
    """The pending notices of the session, as additional context for the
    agent, or "" if there are none (`hyperspace hook --notices`)."""
    return hook_core.handle(_harness(), payload, cfg, notices=True)


def _harness() -> Harness:
    # A local import: the plugin module imports this module.
    from hyperspace_client.builtin.claude_code.plugin import HARNESS

    return HARNESS


def _resolve(
    cfg: Config, adapter: ClaudeCode, session: LocalSession, env: Mapping[str, str]
) -> LocalSession | None:
    """The session whose transcript the hook's process writes, with the rule
    of the CLI (`ClaudeCode.resolve`). The hook of a background job can name
    the job's own id. Only a job continues another session, so the hook of a
    process that is not a job keeps its session. None if the session of the
    job is not known, or if this host has no transcript of it."""
    if not env.get("CLAUDE_JOB_DIR"):
        return session
    state = State(cfg.state_dir)
    try:
        sid = adapter.resolve(session.session_id, state.continued_from(session.harness))
    finally:
        state.close()
    if sid is None:
        return None
    if sid == session.session_id:
        return session

    def mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    found = adapter.find_transcripts(sid)
    if not found:
        return None
    return LocalSession(session.harness, sid, max(found, key=mtime))


def _record_timers(state: State, event: HookEvent, payload: dict[str, Any]) -> None:
    """Keep the records of the crons and wakeups in the session's process,
    for the idle stop of the launcher (Claude Code shows no cron in its
    registry). A Stop payload lists the crons of the process, so the hook
    removes the records of the timers that are gone. A new process, or a
    process that ends, has no timers. A `/clear` ends the conversation, not
    the process."""
    harness, sid = event.session.harness, event.session.session_id
    if event.name == "Stop":
        if event.known:
            for timer in stale_timers(payload, state.timers(harness, sid, 0.0)):
                state.drop_timer(harness, sid, timer)
        return
    if event.name == "PostToolUse":
        change = timer_change(payload, time.time()) if event.known else None
        if change is None:
            return
    elif event.name == "SessionStart":
        if event.source not in hook_core.UNLOCK_SOURCES:
            return
        change = None
    elif event.reason == "clear":
        return
    else:
        change = None
    if change is None:
        state.drop_timers(harness, sid)
    elif change.add:
        state.add_timer(harness, sid, change.timer, change.until)
    else:
        state.drop_timer(harness, sid, change.timer)


def _close_if_done(
    state: State, adapter: ClaudeCode, start: launch_common.Detach
) -> None:
    """At the end of a background job whose session is `done`, close the
    job when its process stops. Claude Code sets `CLAUDE_JOB_DIR` only in
    a background job. Only a job whose session is beyond doubt closes (see
    `Job`)."""
    job_dir = os.environ.get("CLAUDE_JOB_DIR")
    if not job_dir or launch_common.off():
        return
    short = Path(job_dir).name
    harness = adapter.harness
    job = adapter.job(short, state.continued_from(harness))
    sid = job.session_id if job is not None else None
    if sid is None:
        return
    status = state.session(harness, sid).status
    reopened = launch_common.queued_reopen(state, harness, sid)
    if status is not None and status.get("status") == "done" and not reopened:
        start(["--quiet", "launcher", "--close-job", short])
