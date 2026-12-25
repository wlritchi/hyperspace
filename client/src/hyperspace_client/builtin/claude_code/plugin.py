"""The parts of the built-in harness plugin for Claude Code."""

from __future__ import annotations

import logging
import shutil
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

import httpx

from hyperspace_client.api import ApiError
from hyperspace_client.builtin.claude_code import (
    backfill,
    children,
    hooks,
    launcher,
    search,
    trust,
)
from hyperspace_client.builtin.claude_code.adapter import (
    HARNESS as NAME,
)
from hyperspace_client.builtin.claude_code.adapter import (
    TRANSCRIPT,
    ClaudeCode,
)
from hyperspace_client.builtin.claude_code.settings import SETTINGS
from hyperspace_client.builtin.claude_code.status import end_continued
from hyperspace_client.harness_api import (
    API_VERSION,
    AttachWords,
    Candidate,
    Current,
    DriverOptions,
    Harness,
    HarnessContext,
    LocalSession,
    Selection,
    Vocabulary,
)
from hyperspace_client.state import State
from hyperspace_client.sync import Context
from hyperspace_protocol import CAP_LIVENESS

log = logging.getLogger("hyperspace")

# Claude Code sets this in the environment of the session's tools and hooks.
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
# The variables of a Claude Code session that runs this command. The resumed
# session must not get them, or `hyperspace status` would act on the wrong
# session.
SESSION_VARS = (SESSION_ENV, "CLAUDE_JOB_DIR")


def current_session(env: Mapping[str, str]) -> Current | None:
    sid = env.get(SESSION_ENV)
    return Current(sid, SESSION_ENV) if sid else None


def resolve_current(session_id: str, state: State | None) -> str | None:
    """`CLAUDE_CODE_SESSION_ID` can hold the own id of a background job (see
    `ClaudeCode.resolve`). `state` gives the sessions that continued in an
    id."""
    continued = state.continued_from(NAME) if state else None
    return ClaudeCode().resolve(session_id, continued)


# The words of the session brief.
VOCABULARY = Vocabulary(
    ask_tool="AskUserQuestion",
    skill_verb="load",
    local_events="this process (a cron, a Monitor, a background task)",
)


# The words of `hyperspace attach` for the sessions of Claude Code.
WORDS = AttachWords(
    running=launcher.RUNNING,
    stopped=launcher.STOPPED,
    no_process="no job",
    terminal="{sid} runs in a terminal (pid {pid}); Claude Code cannot attach to it",
    ended_note="the job is removed",
    ended="its job is removed",
)


class Driver:
    """The driver part: the launcher of background jobs."""

    def __init__(self, hctx: HarnessContext) -> None:
        self.cfg = hctx.config
        self.claude: str = hctx.settings["bin"]
        self.args: list[str] = hctx.settings["args"]
        self.idle_stop: float = hctx.settings["idle_stop_minutes"] * 60.0
        self.config_dir = ClaudeCode().config_dir
        self.close_job: Callable[[Context, str], None] | None = self._close_job
        self.close: Callable[[Context, str, float], str | None] | None = None

    def unavailable(self) -> str | None:
        if shutil.which(self.claude):
            return None
        return f"{self.claude} not on the PATH"

    def direct_unavailable(self) -> str | None:
        # The launcher reports a failed start of `claude` itself.
        return None

    def make(self, ctx: Context, options: DriverOptions) -> launcher.Launcher:
        cfg = self.cfg
        extra: dict[str, Any] = {}
        if options.max_sessions is not None:
            extra["max_sessions"] = options.max_sessions
        if options.launches is not None:
            extra["launches"] = options.launches
        if options.launcher:
            extra["idle_stop"] = self.idle_stop
        if options.interactive:
            extra["run_claude"] = launcher.run_bg_trusting
        return launcher.Launcher(
            ctx,
            cast(ClaudeCode, ctx.adapter),
            self.claude,
            cfg.heartbeat_interval,
            None,
            resume_held=options.resume_held,
            stay=options.stay,
            claude_args=self.args,
            workspace=options.workspace,
            **extra,
        )

    def _close_job(self, ctx: Context, job: str) -> None:
        launcher.close_after_exit(ctx, ClaudeCode(), job, self.claude)

    def heartbeat(self, ctx: Context, session_id: str, event: str) -> None:
        adapter = cast(ClaudeCode, ctx.adapter)
        try:
            if not ctx.api.has_capability(CAP_LIVENESS):
                return
            groups = adapter.live_processes(ctx.state.continued_from(adapter.harness))
            if event == "SessionEnd":
                # The process can still be alive while its SessionEnd hook
                # runs. It is live for each id that it can write.
                groups = [ids for ids in groups if session_id not in ids]
            live = list(dict.fromkeys(sid for ids in groups for sid in ids))
            launcher.send_heartbeat(ctx, adapter, live, self.cfg.heartbeat_interval)
        except (ApiError, httpx.HTTPError) as exc:
            log.info("%s: no heartbeat: %s", session_id, exc)


class Tail:
    def __init__(self, hctx: HarnessContext) -> None:
        pass

    def log(self, paths: Sequence[str]) -> str | None:
        return TRANSCRIPT if TRANSCRIPT in paths else None

    def prompts(self, data: bytes) -> int:
        return ClaudeCode.prompts(data)

    def format_tail(self, data: bytes, turns: int) -> str:
        return ClaudeCode.format_tail(data, turns)


class Sync:
    def __init__(self, hctx: HarnessContext) -> None:
        pass

    def before_sweep(self, ctx: Context) -> None:
        # Before the syncs, so that the first sync of a new child session
        # sends its links.
        try:
            linked = children.link_children(ctx, cast(ClaudeCode, ctx.adapter))
            log.info(
                "sweep: children: %d classified, %d linked, %d with no parent, %d sent",
                linked.classified,
                linked.linked,
                linked.unlinked,
                linked.sent,
            )
        except Exception as exc:  # noqa: BLE001
            # The links must not stop the backup.
            log.warning("sweep: children: %s: %s", type(exc).__name__, exc)

    def after_sync(self, ctx: Context, session: LocalSession) -> None:
        # The copy of a session in a background job can come after the sync
        # of the session's link to the job, or before it. Thus the syncs of
        # both check.
        end_continued(ctx, cast(ClaudeCode, ctx.adapter), session.session_id)


class Backfill:
    def __init__(self, hctx: HarnessContext) -> None:
        self.claude: str = hctx.settings["bin"]

    def select(
        self,
        ctx: Context,
        since: float,
        now: float,
        *,
        retry: bool,
        limit: int | None,
        excluded: Callable[[str], bool],
    ) -> Selection:
        return backfill.select(
            ctx,
            cast(ClaudeCode, ctx.adapter),
            since,
            now,
            retry=retry,
            limit=limit,
            excluded=excluded,
        )

    def run(
        self,
        ctx: Context,
        candidates: list[Candidate],
        *,
        rate: float,
        timeout: float,
        report: Callable[[str], None],
    ) -> Counter[str]:
        return backfill.run(
            ctx,
            cast(ClaudeCode, ctx.adapter),
            candidates,
            claude=self.claude,
            rate=rate,
            timeout=timeout,
            report=report,
        )


def _adapter(hctx: HarnessContext) -> ClaudeCode:
    return ClaudeCode()


HARNESS = Harness(
    api_version=API_VERSION,
    name=NAME,
    display_name="Claude Code",
    models={"opus": "opus", "sonnet": "sonnet", "haiku": "haiku"},
    files=_adapter,
    settings=SETTINGS,
    session_vars=SESSION_VARS,
    current_session=current_session,
    statusline=lambda line: line.command("session_id"),
    resolve_current=resolve_current,
    vocabulary=VOCABULARY,
    attach_words=WORDS,
    restorer=_adapter,
    hooks=hooks.Hooks,
    driver=Driver,
    tail=Tail,
    sync=Sync,
    backfill=Backfill,
    search=search.Search,
    trust=trust.make,
)
