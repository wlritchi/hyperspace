"""`hyperspace hook`: the work of each hook event, for all harnesses. See
"Hook events" in the harness plugins spec.

The `hooks` part of the harness plugin translates the payload of a hook
into events (`HookEvent`), and the output of the core (`Reply`) into the
output that the harness reads. The core does this for each event:

| Event        | Work                                                         |
| ------------ | ------------------------------------------------------------ |
| SessionStart | Save the launch links and the project of the process; start a checkpoint, a sweep at most once an hour, and the launcher if it does not run; give the brief and the notices. At a start or resume, the syncs can read the keyring |
| TurnStart    | The status (a prompt with the wake prefix is not by the user); start a checkpoint; give the notices, or a block if the session lives elsewhere. At the first turn of a resumed process (`resumed`), first the lease check and the start work of a SessionStart |
| Activity, AskStart, AskEnd, TurnEnd | The status; start a checkpoint        |
| SessionEnd   | Start a checkpoint with no wait                              |
| Notices      | Give the pending notices, and nothing else                   |
| Other kinds  | Start a checkpoint                                           |

Then the plugin's `extra` does the work of the harness that the vocabulary
does not have.

A hook queues a status write (see `status.py`), and the checkpoint sends
it. The checkpoints and the sweeps run in detached processes, so that the
hook returns at once and the work outlives the session.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, cast

import httpx

from hyperspace_client import launch_common, projects, registry, status
from hyperspace_client.api import Api, ApiError
from hyperspace_client.config import Config, ConfigError, harness_context
from hyperspace_client.harness_api import (
    Harness,
    HookEvent,
    HookKit,
    Hooks,
    LocalSession,
    Reply,
    Vocabulary,
    require,
)
from hyperspace_client.notices import (
    check_resume,
    mark_resumed,
    pending_restore_decision,
    resumed_key,
)
from hyperspace_client.state import State
from hyperspace_client.sync import Context
from hyperspace_protocol import StatusEvent

log = logging.getLogger("hyperspace")

SWEEP_EVERY = "3600"
# The sources of a SessionStart at which the user is there to answer a
# passphrase prompt, so that the syncs can read the keyring (see
# "Credentials").
UNLOCK_SOURCES = frozenset({"startup", "resume"})
# The kinds of event that can change the status.
_STATUS_KINDS = frozenset({"TurnStart", "Activity", "AskStart", "AskEnd", "TurnEnd"})


def session_brief(vocabulary: Vocabulary, session_id: str) -> str:
    """The text that the hooks give the agent at the start of a session, so
    that the agent knows the backlog model and the skills that give the
    details. See "The session brief" in the follow-ups spec. The id lets the
    agent name this session in the brief of a follow-up: the variable of
    the harness can hold a different id."""
    v = vocabulary
    text = (
        f"[hyperspace] Hyperspace tracks this session ({session_id}). The "
        "user reads the list of open sessions as a backlog of tasks:\n"
        "\n"
        "- One session is one unit of work. Start follow-up work as a new "
        "session. Before you start one, or when you find work that is not "
        f"the task of this session, {v.skill_verb} the skill "
        "hyperspace:followups.\n"
        "- When the work of this session is complete (pushed, merged, or "
        "in a PR that does not need this session), and each follow-up has "
        "started, run `hyperspace done --note '<one-line outcome>'`. If a "
        "follow-up failed to start, do not mark the session done.\n"
        "- Before you end a turn to wait for an event, run "
        "`hyperspace status waiting --wake <kind> --note '<what you wait "
        "for>'`. The kind is `local` if the event comes from inside "
        f"{v.local_events}, else `message` (a message, a PR notification). "
        f"While you wait, do not use {v.ask_tool}: it holds the turn open, so "
        "wakes and messages cannot arrive. The skill hyperspace:session-status "
        "has the details."
    )
    return text + "".join(f"\n- {line}" for line in v.brief_lines)


def handle(
    harness: Harness,
    payload: dict[str, Any],
    cfg: Config,
    notices: bool = False,
    start: launch_common.Detach = launch_common.detach,
) -> str:
    """Act on one hook call of `harness`. Return the text for the hook's
    stdout."""
    hctx = harness_context(cfg, harness)
    hooks = require(harness, "hooks", harness.hooks)(hctx)
    events = hooks.translate(payload, os.environ, notices)
    if not events:
        return ""
    state = State(cfg.state_dir)
    try:
        core = _Core(harness, hooks, cfg, state, start)
        reply = Reply()
        last = events[0]
        for event in map(_wake_rule, events):
            last = event
            reply = reply.add(core.run(event))
            if reply.block is not None:
                break
        reply = reply.add(hooks.extra(events, reply, payload, HookKit(state, start)))
    finally:
        state.close()
    return hooks.render(last, reply)


def queue_status(state: State, event: HookEvent) -> None:
    """Queue the status write that `event` causes: the status work of a hook
    event, also for an event that a driver saw at its tick (see "The tick
    kit" in the observed sessions spec)."""
    if event.kind not in _STATUS_KINDS or not event.known:
        return
    status.on_event(state, _wake_rule(event))


def _wake_rule(event: HookEvent) -> HookEvent:
    """`event`, with `by_user` False for a prompt that the client gave the
    session, for example at a wake. Such a prompt does not reopen a `done`
    session."""
    prompt = event.prompt
    if (
        event.kind == "TurnStart"
        and prompt
        and prompt.startswith(launch_common.WAKE_PREFIX)
    ):
        return replace(event, by_user=False)
    return event


def start_notices(
    state: State,
    session: LocalSession,
    source: str | None,
    known: bool,
    place: Callable[[], str | None],
) -> list[str]:
    """The notices at a SessionStart with `source`. Local state only.
    `place` gives the notice of the plugin about the place of the session
    (`Hooks.start_notice`). If the session is not `known`, the status
    notices stay pending and do not show."""
    pending = pending_restore_decision(state, session)
    if pending is not None:
        return [pending["reason"]]
    parts: list[str] = []
    text = place()
    if text:
        parts.append(text)
    if source == "resume":
        state.put(resumed_key(session), str(time.time()))
    # A done notice tells the agent to stop its turn, but no turn runs at a
    # start. Keep it pending: the prompt that reopens the session drops it,
    # and a turn that continues after a compaction gets it at its next tool
    # call. Until then, tell the agent only of the mark.
    harness, sid = session.harness, session.session_id
    done = state.session(harness, sid).status
    if (
        known
        and done is not None
        and done.get("status") == "done"
        and state.has_notice(harness, sid, "status")
    ):
        parts.append(status.done_start_notice(cast(StatusEvent, done)))
    parts.extend(state.take_notices(harness, sid, "status"))
    return parts


class _Core:
    def __init__(
        self,
        harness: Harness,
        hooks: Hooks,
        cfg: Config,
        state: State,
        start: launch_common.Detach,
    ) -> None:
        self.harness = harness
        self.hooks = hooks
        self.cfg = cfg
        self.state = state
        self.start = start

    def run(self, event: HookEvent) -> Reply:
        if event.kind == "Notices":
            return Reply(tuple(self._take_notices(event)))
        if event.kind == "SessionStart":
            return self._session_start(event)
        if event.kind == "TurnStart":
            return self._turn_start(event)
        self._status(event)
        self._checkpoint(event)
        return Reply()

    # --- Events --------------------------------------------------------------------

    def _session_start(self, event: HookEvent) -> Reply:
        session = event.session
        # Before the first sync, so that it sends the links and the project.
        if event.launch is not None:
            links = event.launch
            launch_common.save_launch_links(
                self.state,
                session.harness,
                session.session_id,
                links.launch,
                links.parent,
                links.origin,
            )
        if event.process is not None:
            projects.claim_process_project(
                self.state,
                session.harness,
                event.process.pid,
                event.process.started,
                session.session_id,
            )
        unlock = event.source in UNLOCK_SOURCES
        self._checkpoint(event, unlock=unlock)
        self._process_start(unlock)
        return Reply((self._brief(event), *self._start_notices(event)))

    def _turn_start(self, event: HookEvent) -> Reply:
        session = event.session
        texts: list[str] = []
        at_prompt = self.hooks.resume_event == "SessionStart"
        if event.resumed:
            blocked = self._check_resume(event, mark=True)
            if blocked is not None:
                return Reply(block=blocked["reason"])
            self._process_start(unlock=True)
            texts.append(self._brief(event))
        self._status(event)
        self._checkpoint(event)
        if at_prompt:
            pending = pending_restore_decision(self.state, session)
            if pending is not None:
                return Reply(block=pending["reason"])
        # After the status: a prompt that reopens the session replaces the
        # done notice with a reopen notice.
        texts += self._take_notices(event)
        if at_prompt:
            blocked = self._check_resume(event)
            if blocked is not None:
                return Reply(block=blocked["reason"])
        return Reply(tuple(texts))

    # --- Parts -----------------------------------------------------------------------

    def _status(self, event: HookEvent) -> None:
        try:
            queue_status(self.state, event)
        except Exception as exc:  # noqa: BLE001
            # The status must not stop the backup.
            log.warning(
                "%s: status: %s: %s",
                event.session.session_id,
                type(exc).__name__,
                exc,
            )

    def _checkpoint(self, event: HookEvent, unlock: bool = False) -> None:
        sync = ["--quiet", "sync", "--checkpoint"]
        sync += ["--transcript", str(event.session.transcript)]
        if event.cwd and self.hooks.sync_cwd:
            sync += ["--cwd", event.cwd]
        sync += ["--event", event.name]
        if event.kind == "SessionEnd":
            sync.append("--no-wait")
        if unlock:
            sync.append("--unlock")
        self.start(sync)

    def _process_start(self, unlock: bool) -> None:
        """The work of a new process of the harness: a sweep at most once an
        hour, and the launcher if none runs. Also on a runner: a launcher
        with `--stay` takes the lock from this one (see "The launcher lock"
        in the session status spec)."""
        extra = ["--unlock"] if unlock else []
        self.start(["--quiet", "sync", "--all", "--if-stale", SWEEP_EVERY, *extra])
        if not launch_common.off():
            run = ["--quiet", "launcher", "--if-absent"]
            if self.harness.name != registry.DEFAULT:
                run += ["--harness", self.harness.name]
            self.start(run + extra)

    def _brief(self, event: HookEvent) -> str:
        """The session brief, or "" if the harness has no vocabulary, if the
        setting `brief` is off, if `exclude_cwd` excludes the workspace, or
        in a backfill turn."""
        vocabulary = self.harness.vocabulary
        if vocabulary is None:
            return ""
        if not self.cfg.brief or os.environ.get(launch_common.SELF_ONLY_ENV) == "1":
            return ""
        harness, sid = event.session.harness, event.session.session_id
        workspace = event.cwd or self.state.session(harness, sid).workspace
        if workspace and self.cfg.excludes(workspace):
            return ""
        brief = session_brief(vocabulary, sid)
        verb = vocabulary.skill_verb.capitalize()
        line = projects.project_brief(self.cfg, self.state, harness, sid, verb)
        return f"{brief}\n{line}" if line else brief

    def _start_notices(self, event: HookEvent) -> list[str]:
        return start_notices(
            self.state,
            event.session,
            event.source,
            event.known,
            lambda: self.hooks.start_notice(event, self.state, self.cfg.host),
        )

    def _take_notices(self, event: HookEvent) -> list[str]:
        """The pending notices. If the session is not known, only the lease
        notices."""
        session = event.session
        keep = None if event.known else "status"
        return self.state.take_notices(session.harness, session.session_id, keep)

    def _check_resume(
        self, event: HookEvent, mark: bool = False
    ) -> dict[str, str] | None:
        """A block decision at the first prompt after a resume, if another
        host holds the lease or the session is conflicted. None if the
        server cannot be reached. With `mark`, this prompt is the first
        after a resume."""
        session = event.session
        try:
            url, token = self.cfg.require_server()
        except ConfigError as exc:
            log.info("%s: no resume check: %s", session.session_id, exc)
            return None
        if mark:
            mark_resumed(self.state, session)
        api = Api(url, token, timeout=2.0, list_timeout=2.0)
        try:
            hctx = harness_context(self.cfg, self.harness)
            adapter = self.harness.files(hctx)
            ctx = Context(
                api=api, state=self.state, adapter=adapter, host=self.cfg.host
            )
            return check_resume(ctx, session)
        except (ApiError, httpx.HTTPError) as exc:
            log.info("%s: no resume check: %s", session.session_id, exc)
            return None
        finally:
            api.close()
