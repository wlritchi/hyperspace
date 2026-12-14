"""`hyperspace hook --harness agy`: the hooks of the agy plugin.

The plugin's hook script forwards each hook to this command, with the hook's
JSON on stdin. See "Hook actions" in the agy plugin spec.

| Event                     | Action                                         |
| ------------------------- | ---------------------------------------------- |
| SessionStart              | The brief and the notices; start a checkpoint, the launcher if it does not run, and a sweep at most once an hour |
| PreInvocation, a turn start | The status; at the first turn of the agy process, the brief, the resume check, and the start work of SessionStart; the notices; start a checkpoint |
| PreInvocation, other calls | The notices (the script runs the CLI only if a notice waits) |
| PreToolUse, ask_question  | `ready`, reason `asked`; start a checkpoint    |
| PostToolUse, ask_question | `working` after the answer; start a checkpoint |
| Stop                      | The status; start a checkpoint                 |

Only the hooks of the root conversation act. agy runs hooks synchronously,
so the slow work runs in detached processes. The output of each event is
JSON for agy, or "" when the hook script must print its own fallback.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx

from hyperspace_client import launch_common, projects
from hyperspace_client.api import Api, ApiError
from hyperspace_client.builtin.agy import turns as agy_turns
from hyperspace_client.builtin.agy.adapter import ASK_TOOL, HARNESS, Agy
from hyperspace_client.builtin.agy.status import on_agy_hook
from hyperspace_client.config import Config, ConfigError
from hyperspace_client.harness_api import LocalSession
from hyperspace_client.launch_common import process_start
from hyperspace_client.notices import check_resume, mark_resumed
from hyperspace_client.state import State
from hyperspace_client.sync import Context

log = logging.getLogger("hyperspace")

EVENTS = frozenset(
    {"SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"}
)
SWEEP_EVERY = "3600"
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


def handle(
    payload: dict[str, Any],
    cfg: Config,
    start: launch_common.Detach = launch_common.detach,
) -> str:
    """Act on one agy hook event. Return the text for the hook's stdout."""
    event = _str(payload, "hookEventName")
    if event not in EVENTS:
        return ""
    found = _session(payload)
    if found is None:
        return ""
    adapter, session = found
    if event in ("PreToolUse", "PostToolUse"):
        call = payload.get("toolCall")
        if not isinstance(call, dict) or call.get("name") != ASK_TOOL:  # pyright: ignore[reportUnknownMemberType]
            return ""
    pid = agy_process(adapter, session.session_id)
    hook = _Hook(cfg, adapter, session, payload, event, pid, process_start(pid), start)
    state = State(cfg.state_dir)
    try:
        return hook.run(state)
    finally:
        state.close()


class _Hook:
    def __init__(
        self,
        cfg: Config,
        adapter: Agy,
        session: LocalSession,
        payload: dict[str, Any],
        event: str,
        pid: int,
        started: str,
        start: launch_common.Detach,
    ) -> None:
        self.cfg = cfg
        self.adapter = adapter
        self.session = session
        self.sid = session.session_id
        self.payload = payload
        self.event = event
        self.pid = pid
        self.started = started
        self.start = start

    def run(self, state: State) -> str:
        if self.event == "SessionStart":
            return self._session_start(state)
        if self.event == "PreInvocation":
            if _int(self.payload, "invocationNum") == 0:
                return self._turn_start(state)
            return _inject(state.take_notices(HARNESS, self.sid))
        if self.event == "PreToolUse":
            self._status(state)
            self._turn(state, asked=time.time())
            self._checkpoint()
            return ""
        if self.event == "PostToolUse":
            self._status(state)
            self._turn(state, asked=None)
            self._checkpoint()
            return ""
        self._status(state)
        self._turn(
            state,
            running=False,
            ended=time.time(),
            fully_idle=self.payload.get("fullyIdle") is not False,
            asked=None,
        )
        self._checkpoint()
        return ""

    # --- Events --------------------------------------------------------------------

    def _session_start(self, state: State) -> str:
        """A new conversation: its first prompt (P-2). The turn start that
        follows does the status."""
        # Before the first sync, so that it writes the project that the user
        # selected in `attach --new`.
        projects.claim_process_project(state, HARNESS, self.pid, self.started, self.sid)
        self._process_start(unlock=True)
        self._checkpoint(unlock=True)
        state.put(_BRIEFED.format(self.sid), self._process())
        # A new conversation has no done mark, so all notices can show.
        return _inject([self._brief(state), *state.take_notices(HARNESS, self.sid)])

    def _turn_start(self, state: State) -> str:
        texts: list[str] = []
        if state.get(_BRIEFED.format(self.sid)) != self._process():
            # The first turn of this agy process: agy runs no SessionStart
            # at a resume (P-2).
            state.put(_BRIEFED.format(self.sid), self._process())
            blocked = self._resume_check(state)
            if blocked is not None:
                return _block(blocked)
            self._process_start(unlock=True)
            texts.append(self._brief(state))
        user = self.adapter.user_prompt_at(
            self.session.transcript, _int(self.payload, "initialNumSteps") - 1
        )
        self._status(state, user_prompt=user)
        self._turn(state, running=True, asked=None)
        self._checkpoint()
        # After the status: a prompt that reopens the session replaces the
        # done notice with a reopen notice.
        texts += state.take_notices(HARNESS, self.sid)
        return _inject(texts)

    # --- Parts -----------------------------------------------------------------------

    def _process(self) -> str:
        return f"{self.pid}:{self.started}"

    def _status(self, state: State, user_prompt: bool = False) -> None:
        try:
            on_agy_hook(state, self.sid, self.event, self.payload, user_prompt)
        except Exception as exc:  # noqa: BLE001
            # The status must not stop the backup.
            log.warning("%s: status: %s: %s", self.sid, type(exc).__name__, exc)

    def _turn(self, state: State, **changes: Any) -> None:
        turn = agy_turns.load(state, self.sid)
        if turn is None or not turn.of(self.pid, self.started):
            turn = agy_turns.Turn(self.pid, self.started)
        for key, value in changes.items():
            setattr(turn, key, value)
        agy_turns.save(state, self.sid, turn)

    def _checkpoint(self, unlock: bool = False) -> None:
        sync = ["--quiet", "sync", "--checkpoint"]
        sync += ["--transcript", str(self.session.transcript), "--event", self.event]
        self.start(sync + ["--unlock"] if unlock else sync)

    def _process_start(self, unlock: bool) -> None:
        """The work of a new agy process, as the Claude Code SessionStart
        hook does it: a sweep at most once an hour, and the launcher of the
        agy driver if none runs."""
        extra = ["--unlock"] if unlock else []
        self.start(["--quiet", "sync", "--all", "--if-stale", SWEEP_EVERY, *extra])
        if not launch_common.off():
            self.start(
                ["--quiet", "launcher", "--if-absent", "--harness", HARNESS, *extra]
            )

    def _brief(self, state: State) -> str:
        """The session brief, or "" if the setting `brief` is off, if
        `exclude_cwd` excludes the workspace, or in a backfill turn."""
        if not self.cfg.brief or os.environ.get(launch_common.SELF_ONLY_ENV) == "1":
            return ""
        workspace = (
            _str(self.payload, "cwd") or state.session(HARNESS, self.sid).workspace
        )
        if workspace and self.cfg.excludes(workspace):
            return ""
        brief = self.adapter.session_brief(self.sid)
        line = projects.project_brief(self.cfg, state, HARNESS, self.sid, "Read")
        return f"{brief}\n{line}" if line else brief

    def _resume_check(self, state: State) -> str | None:
        """The reason to block the first turn of a resumed process, if
        another host holds the lease or the session is conflicted."""
        try:
            url, token = self.cfg.require_server()
        except ConfigError as exc:
            log.info("%s: no resume check: %s", self.sid, exc)
            return None
        mark_resumed(state, self.session)
        api = Api(url, token, timeout=2.0, list_timeout=2.0)
        try:
            ctx = Context(
                api=api, state=state, adapter=self.adapter, host=self.cfg.host
            )
            decision = check_resume(ctx, self.session)
        except (ApiError, httpx.HTTPError) as exc:
            log.info("%s: no resume check: %s", self.sid, exc)
            return None
        finally:
            api.close()
        return decision["reason"] if decision is not None else None
