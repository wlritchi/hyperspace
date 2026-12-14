"""The status transitions of Claude Code hooks, and the end of a session
that continued in a background job. See "Transitions" in the session status
spec."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from hyperspace_client.builtin.claude_code.adapter import ClaudeCode, Job, event_prompt
from hyperspace_client.harness_api import LocalSession
from hyperspace_client.state import State
from hyperspace_client.status import (
    Known,
    apply_want,
    known_of,
    make_want,
    queue,
    send_wanted,
    seq,
)
from hyperspace_client.sync import Context

log = logging.getLogger("hyperspace")

# The hook events that can change the status.
STATUS_EVENTS = frozenset(
    {
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "Notification",
        "Stop",
    }
)
_ASK_TOOL = "AskUserQuestion"
_PERMISSION_PROMPT = "permission_prompt"


def transition(
    event: str, payload: dict[str, Any], known: Known, in_flight: int
) -> dict[str, Any] | None:
    """The status write that a hook event causes, or None.

    Assumptions about Claude Code that need a live check are in this
    function only: a turn that a cron starts fires UserPromptSubmit or at
    least PreToolUse; a permission prompt fires Notification with
    `notification_type` "permission_prompt"; AskUserQuestion fires
    PreToolUse, and PostToolUse after the user answers; a channel event or a
    task notification fires UserPromptSubmit with the event as the prompt,
    also when it is added to a turn that runs."""
    if payload.get("agent_id"):
        # A subagent's tool calls do not change the main agent's status.
        return None
    current = known.status
    if event == "UserPromptSubmit":
        if current == "done":
            if event_prompt(payload.get("prompt")):
                # A message or a task notification does not reopen a `done`
                # session.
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
    tool = payload.get("tool_name")
    if event == "PreToolUse":
        if tool == _ASK_TOOL:
            return make_want("ready", reason="asked")
        if current in (None, "ready", "waiting") and known.declared is None:
            # A turn that started with no prompt, for example from a cron. Or
            # the first turn of a new job: its first UserPromptSubmit comes
            # before its transcript has a conversation, so that hook writes
            # no status. The base of the write keeps a status from a
            # different writer that the client did not see.
            return make_want("working")
        return None
    if event in ("PostToolUse", "PostToolUseFailure"):
        if current == "ready" and known.reason == "asked":
            return make_want("working")
        return None
    if event == "Notification":
        if payload.get("notification_type") == _PERMISSION_PROMPT:
            return make_want("ready", reason="asked")
        return None
    if event == "Stop":
        if known.declared is not None:
            if known.explicit:
                return None
            # A question or a permission prompt replaced the declaration in
            # this turn. The declaration applies again when the turn ends.
            return {**known.declared}
        if in_flight > 0:
            return make_want("waiting", wake="local", excerpt=True)
        return make_want("ready", reason="idle", excerpt=True)
    return None


def on_hook(
    state: State,
    adapter: ClaudeCode,
    harness: str,
    session_id: str,
    event: str,
    payload: dict[str, Any],
) -> None:
    """Queue the status write that a hook event causes."""
    # Read the queue before the record. A sync saves the event of a queued
    # write before it removes the write from the queue, so a write that is
    # not in the queue is in the record.
    queued = state.wanted_status(harness, session_id)
    record = state.session(harness, session_id)
    in_flight = adapter.in_flight() if event == "Stop" else 0
    want = transition(event, payload, known_of(record, queued), in_flight)
    apply_want(
        state,
        record,
        queued,
        want,
        turn_edge=event in ("Stop", "UserPromptSubmit"),
        prompt=event == "UserPromptSubmit",
    )


# --- Sessions that continued in a background job ------------------------------------

# The state key that records, for a session S, the job id J for which the
# client already decided whether to mark S done (see `end_continued`).
_CONTINUED_KEY = "continued_done:{}:{}"


def end_continued(
    ctx: Context,
    adapter: ClaudeCode,
    synced: str | None = None,
    jobs: Sequence[Job] | None = None,
) -> None:
    """Mark `done` each session S that continued in a background job J,
    when J copied the conversation of S into its own transcript (see
    "Transitions" in the session status spec). The work then continues in
    J, and S gets no more records, so S must not stay open next to J.

    With `synced`, only the sessions where `synced` is S or J. The caller
    holds the sync lock of `synced`. With no `synced` (the launcher), each
    such session. `jobs` is `adapter.jobs()`, if the caller has it. If
    another process holds the sync lock of S, a later call decides."""
    h = adapter.harness
    state = ctx.state
    continued = state.continued_from(h)
    pairs = [
        (source, target)
        for target, sources in continued.items()
        for source in sources
        if synced in (None, source, target)
        and state.get(_CONTINUED_KEY.format(h, source)) != target
    ]
    if not pairs:
        return
    by_own: dict[str, list[Job]] = {}
    for job in adapter.jobs(continued) if jobs is None else jobs:
        by_own.setdefault(job.own_id, []).append(job)
    for source, target in pairs:
        found = by_own.get(target, [])
        # The session of the job is its own id only if the job copied a
        # conversation into the transcript of its own id and resumes no
        # other session (see `Job`). Before the copy, and in the older job
        # shape, the job can write the transcript of S.
        if len(found) != 1 or found[0].session_id != target:
            continue
        if source == synced:
            _end_continued(ctx, adapter, source, target)
            continue
        with state.try_lock(h, source) as locked:
            if locked:
                _end_continued(ctx, adapter, source, target)


def _end_continued(ctx: Context, adapter: ClaudeCode, source: str, target: str) -> None:
    """`end_continued` for one session `source` that continued in the job
    `target`. The caller holds the sync lock of `source`."""
    h = adapter.harness
    state = ctx.state
    key = _CONTINUED_KEY.format(h, source)
    if state.get(key) == target:
        return
    # `is_running` counts the process of the job as a process of S, because
    # S continued in it. Only a process under the id of S, or a job whose
    # state names S, can write S now.
    if adapter.own_process_runs(source):
        return
    # The links that the caller read can be out of date: a sync of S can
    # save a later link before the caller gets the lock. The transcript
    # keeps the records of the earlier links, so only the last link counts,
    # in the saved metadata and in each local transcript.
    record = state.session(h, source)
    links = record.metadata.get("links")
    if not isinstance(links, dict) or links.get("continued_in") != target:
        return
    transcripts = adapter.find_transcripts(source)
    if not transcripts or adapter.continued_in(source, last=True) != {target}:
        return
    # Read the queue before the record, as `on_hook` does.
    queued = state.wanted_status(h, source)
    record = state.session(h, source)
    write = known_of(record, queued).status != "done"
    if write:
        # Not explicit: the client infers this, as a hook does. A prompt or
        # `hyperspace reopen` reopens S as usual. An explicit done from
        # outside the session gives a notice, but no agent runs in S.
        want = make_want("done", note=f"continued in {target}")
        want["base_seq"] = seq(record.status)
        # This replaces a queued write of a hook of J from before the copy,
        # when the hooks of J acted on S.
        queue(state, h, source, want, queued)
    # Decide only once for each job. Thus a later `hyperspace reopen` of S,
    # or a resume of S, stays open.
    state.put(key, target)
    if write:
        log.info("%s: done; continued in %s", source, target)
        send_wanted(ctx, LocalSession(h, source, transcripts[0]))
