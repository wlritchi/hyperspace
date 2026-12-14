"""`hyperspace hook`: the entry point for the harness hooks.

The plugin forwards every hook to this command, with the hook's JSON on
stdin, so all hook behavior is here and the plugin never changes with the
client. See "Plugin" in the spec.

| Event                      | Action                                        |
| -------------------------- | --------------------------------------------- |
| SessionStart               | Print the session brief and the notices (no network, except one state read with a 2-second limit when the saved project summary is older than 10 minutes); start a checkpoint, the launcher if it does not run, and a sweep at most once an hour; at a start or resume, these can read the keyring, and the timer records go away |
| UserPromptSubmit           | Start a checkpoint; at the first prompt after a resume, print a block decision if the session lives elsewhere |
| PostToolUse                | Start a checkpoint; record a cron or a scheduled wakeup that the tool made or removed |
| Stop                       | Start a checkpoint; remove the records of the timers that are gone |
| SessionEnd                 | Start a checkpoint with no wait; for a `done` background job, start the close of the job; remove the timer records |
| Other events in `CHECKPOINT_EVENTS` | Start a checkpoint                   |
| Any other event            | Nothing                                       |

Events in `STATUS_EVENTS` also queue a status write (see `status.py`), which
the checkpoint sends. With `--notices`, the hook only prints the pending
notices for the agent, for the plugin's synchronous PostToolUse hook.

In a background job whose session is not known (`ClaudeCode.resolve`), or
whose session has no transcript on this host, the hooks queue no status write, start no job close, and show no status notice:
the status notices stay pending. The checkpoint, the lease notices and the
restore and resume checks use the session of the payload.

Checkpoints and sweeps run in a detached process, so that the hook returns
at once and the work outlives the session.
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
from hyperspace_client.builtin.claude_code.adapter import (
    ClaudeCode,
    stale_timers,
    timer_change,
)
from hyperspace_client.builtin.claude_code.notices import session_start_notice
from hyperspace_client.builtin.claude_code.status import STATUS_EVENTS, on_hook
from hyperspace_client.config import Config, ConfigError
from hyperspace_client.harness_api import LocalSession
from hyperspace_client.notices import check_resume, pending_restore_decision
from hyperspace_client.state import State
from hyperspace_client.sync import Context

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
SWEEP_EVERY = "3600"
UNLOCK_SOURCES = frozenset({"startup", "resume"})


def _str(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def handle(
    payload: dict[str, Any],
    cfg: Config,
    start: launch_common.Detach = launch_common.detach,
) -> str:
    """Act on one hook event. Return the text for the hook's stdout."""
    event = _str(payload, "hook_event_name")
    transcript = _str(payload, "transcript_path")
    if event is None or transcript is None:
        return ""
    if event != "SessionStart" and event not in CHECKPOINT_EVENTS:
        return ""
    cwd = _str(payload, "cwd")
    adapter = ClaudeCode()
    session = adapter.session_for_transcript(Path(transcript))
    if session is None:
        return ""
    resolved = _resolve(cfg, adapter, session)
    # If the session of the job is not known, write no status and show no
    # status notice. The backup and the lease checks use the session of the
    # payload.
    known = resolved is not None
    if resolved is None:
        log.info("%s: no status: the job's session is not known", session.session_id)
    else:
        session = resolved
    marker = (
        adapter.launch_marker(_str(payload, "source"), os.environ, session.session_id)
        if event == "SessionStart"
        else None
    )
    if marker:
        state = State(cfg.state_dir)
        try:
            launch_common.save_launch_links(
                state, session.harness, session.session_id, *marker
            )
        finally:
            state.close()
    if event in ("PostToolUse", "Stop", "SessionStart", "SessionEnd"):
        _record_timers(cfg, session, event, payload, known)
    transcript = str(session.transcript)
    if event in STATUS_EVENTS and known:
        try:
            state = State(cfg.state_dir)
            try:
                on_hook(
                    state, adapter, session.harness, session.session_id, event, payload
                )
            finally:
                state.close()
        except Exception as exc:  # noqa: BLE001
            # The status must not stop the backup.
            log.warning(
                "%s: status: %s: %s", session.session_id, type(exc).__name__, exc
            )

    # At a session start or resume, the user is there to answer a passphrase
    # prompt, so these syncs can read the keyring (see "Credentials").
    unlock = event == "SessionStart" and _str(payload, "source") in UNLOCK_SOURCES
    sync = ["--quiet", "sync", "--checkpoint", "--transcript", transcript]
    if cwd:
        sync += ["--cwd", cwd]
    sync += ["--event", event]
    if event == "SessionEnd":
        sync.append("--no-wait")
    if unlock:
        sync.append("--unlock")
    start(sync)

    if event == "SessionEnd":
        _close_if_done(cfg, adapter, start)

    if event == "SessionStart":
        sweep = ["--quiet", "sync", "--all", "--if-stale", SWEEP_EVERY]
        start(sweep + ["--unlock"] if unlock else sweep)
        # Also on a runner: a launcher with `--stay` takes the lock from this
        # one (see "The launcher lock" in the session status spec).
        if not launch_common.off():
            run = ["--quiet", "launcher", "--if-absent"]
            start(run + ["--unlock"] if unlock else run)
        state = State(cfg.state_dir)
        try:
            brief = _brief(cfg, adapter, state, session, cwd)
            text = session_start_notice(
                state,
                adapter,
                session,
                cfg.host,
                cwd,
                _str(payload, "source"),
                status_notices=known,
            )
        finally:
            state.close()
        return "\n\n".join(t for t in (brief, text) if t)

    if event == "UserPromptSubmit":
        state = State(cfg.state_dir)
        try:
            pending = pending_restore_decision(state, session)
            if pending is not None:
                return json.dumps(pending)
            notices = state.take_notices(
                session.harness, session.session_id, None if known else "status"
            )
            decision = None
            try:
                url, token = cfg.require_server()
            except ConfigError as exc:
                log.info("%s: no resume check: %s", session.session_id, exc)
            else:
                api = Api(url, token, timeout=2.0, list_timeout=2.0)
                try:
                    ctx = Context(api=api, state=state, adapter=adapter, host=cfg.host)
                    decision = check_resume(ctx, session)
                except (ApiError, httpx.HTTPError) as exc:
                    log.info("%s: no resume check: %s", session.session_id, exc)
                finally:
                    api.close()
        finally:
            state.close()
        if decision is not None:
            return json.dumps(decision)
        return "\n\n".join(notices)
    return ""


def _brief(
    cfg: Config,
    adapter: ClaudeCode,
    state: State,
    session: LocalSession,
    cwd: str | None,
) -> str:
    """The session brief for the SessionStart hook, or "" if the setting
    `brief` is off, if `exclude_cwd` excludes the workspace, or in a backfill
    turn."""
    if not cfg.brief or os.environ.get(launch_common.SELF_ONLY_ENV) == "1":
        return ""
    workspace = cwd or state.session(session.harness, session.session_id).workspace
    if workspace and cfg.excludes(workspace):
        return ""
    brief = adapter.session_brief(session.session_id)
    line = projects.project_brief(
        cfg, state, session.harness, session.session_id, "Load"
    )
    return f"{brief}\n{line}" if line else brief


def _resolve(
    cfg: Config, adapter: ClaudeCode, session: LocalSession
) -> LocalSession | None:
    """The session whose transcript the hook's process writes, with the rule
    of the CLI (`ClaudeCode.resolve`). The hook of a background job can name
    the job's own id. Only a job continues another session, so the hook of a
    process that is not a job keeps its session. None if the session of the
    job is not known, or if this host has no transcript of it."""
    if not os.environ.get("CLAUDE_JOB_DIR"):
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


def _record_timers(
    cfg: Config,
    session: LocalSession,
    event: str,
    payload: dict[str, Any],
    known: bool,
) -> None:
    """Keep the records of the crons and wakeups in the session's process,
    for the idle stop of the launcher (Claude Code shows no cron in its
    registry). A Stop payload lists the crons of the process, so the hook
    removes the records of the timers that are gone. A new process, or a
    process that ends, has no timers. A `/clear` ends the conversation, not
    the process."""
    if event == "Stop":
        if known:
            _drop_stale_timers(cfg, session, payload)
        return
    if event == "PostToolUse":
        change = timer_change(payload, time.time()) if known else None
        if change is None:
            return
    elif event == "SessionStart":
        if _str(payload, "source") not in UNLOCK_SOURCES:
            return
        change = None
    elif _str(payload, "reason") == "clear":
        return
    else:
        change = None
    state = State(cfg.state_dir)
    try:
        harness, sid = session.harness, session.session_id
        if change is None:
            state.drop_timers(harness, sid)
        elif change.add:
            state.add_timer(harness, sid, change.timer, change.until)
        else:
            state.drop_timer(harness, sid, change.timer)
    finally:
        state.close()


def _drop_stale_timers(
    cfg: Config, session: LocalSession, payload: dict[str, Any]
) -> None:
    state = State(cfg.state_dir)
    try:
        harness, sid = session.harness, session.session_id
        for timer in stale_timers(payload, state.timers(harness, sid, 0.0)):
            state.drop_timer(harness, sid, timer)
    finally:
        state.close()


def _close_if_done(
    cfg: Config, adapter: ClaudeCode, start: launch_common.Detach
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
    state = State(cfg.state_dir)
    try:
        job = adapter.job(short, state.continued_from(harness))
        sid = job.session_id if job is not None else None
        if sid is None:
            return
        status = state.session(harness, sid).status
        reopened = launch_common.queued_reopen(state, harness, sid)
    finally:
        state.close()
    if status is not None and status.get("status") == "done" and not reopened:
        start(["--quiet", "launcher", "--close-job", short])


def notices(payload: dict[str, Any], cfg: Config) -> str:
    """The pending notices of the session, as additional context for the
    agent, or "" if there are none."""
    if payload.get("agent_id"):
        # The context goes to the subagent. Keep the notices for the main
        # agent's next tool call or prompt.
        return ""
    transcript = _str(payload, "transcript_path")
    adapter = ClaudeCode()
    session = adapter.session_for_transcript(Path(transcript)) if transcript else None
    if session is None:
        return ""
    resolved = _resolve(cfg, adapter, session)
    # If the session of the job is not known, show only the lease notices.
    keep = "status" if resolved is None else None
    session = resolved or session
    state = State(cfg.state_dir)
    try:
        texts = state.take_notices(session.harness, session.session_id, keep)
    finally:
        state.close()
    if not texts:
        return ""
    output = {
        "hookSpecificOutput": {
            "hookEventName": _str(payload, "hook_event_name") or "PostToolUse",
            "additionalContext": "\n\n".join(texts),
        }
    }
    return json.dumps(output)
