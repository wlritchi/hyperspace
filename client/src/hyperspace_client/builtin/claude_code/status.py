"""The status of Claude Code sessions: the translation of a hook into the
event of the one state machine (`status.transition`), and the end of a
session that continued in a background job. See "Transitions" in the
session status spec."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from hyperspace_client import status
from hyperspace_client.builtin.claude_code.adapter import ClaudeCode, Job
from hyperspace_client.builtin.claude_code.hooks import event_of
from hyperspace_client.harness_api import LocalSession
from hyperspace_client.state import State
from hyperspace_client.status import (
    Known,
    known_of,
    make_want,
    queue,
    send_wanted,
    seq,
)
from hyperspace_client.sync import Context

log = logging.getLogger("hyperspace")


def transition(
    event: str, payload: dict[str, Any], known: Known, in_flight: int
) -> dict[str, Any] | None:
    """The status write that the hook `event` causes, or None: the event of
    the hook in the one state machine. `in_flight` is the number of
    background tasks at a Stop."""
    session = LocalSession("", "", Path())
    hook = event_of(event, payload, session, pending=in_flight > 0)
    return status.transition(hook, known)


def on_hook(
    state: State,
    adapter: ClaudeCode,
    harness: str,
    session_id: str,
    event: str,
    payload: dict[str, Any],
) -> None:
    """Queue the status write that a hook event causes."""
    pending = event == "Stop" and adapter.in_flight() > 0
    session = LocalSession(harness, session_id, Path())
    status.on_event(state, event_of(event, payload, session, pending=pending))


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
