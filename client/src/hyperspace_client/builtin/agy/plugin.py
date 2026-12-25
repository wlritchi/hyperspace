"""The parts of the built-in harness plugin for agy (Antigravity CLI)."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

from hyperspace_client import config as config_mod
from hyperspace_client.builtin.agy import driver, hooks, install, search
from hyperspace_client.builtin.agy.adapter import HARNESS as NAME
from hyperspace_client.builtin.agy.adapter import (
    LOG,
    SESSION_ENV,
    Agy,
    default_data_dir,
)
from hyperspace_client.builtin.agy.settings import SETTINGS
from hyperspace_client.builtin.agy.trust import AgyTrust
from hyperspace_client.harness_api import (
    API_VERSION,
    SOCKET,
    SOCKET_ENV,
    AttachWords,
    Current,
    DriverOptions,
    Harness,
    HarnessContext,
    Tmux,
    Vocabulary,
    tmux_config,
)
from hyperspace_client.sync import Context


def current_session(env: Mapping[str, str]) -> Current | None:
    """In agy, the session is the conversation (G-6 in the agy sessions
    spec)."""
    sid = env.get(SESSION_ENV)
    return Current(sid, SESSION_ENV) if sid else None


# The words of the session brief. See "The session brief" in the follow-ups
# spec; the tools are agy's.
VOCABULARY = Vocabulary(
    ask_tool="ask_question",
    skill_verb="read",
    local_events="this agy process (a background task or a subagent)",
    brief_lines=(
        (
            "Run `hyperspace` commands with `BypassSandbox: true`: the CLI "
            "needs the Hyperspace configuration, local state, and network "
            "access, which agy's terminal sandbox blocks."
        ),
    ),
    skill_notes={
        "sandbox": (
            "In agy, run `hyperspace` commands with `BypassSandbox: true`: the "
            "CLI needs the Hyperspace configuration, local state, and network "
            "access, which agy's terminal sandbox blocks."
        ),
        "launch_sandbox": (
            "In agy, run `hyperspace` commands (`hyperspace ls`, `hyperspace "
            "launch`) with `BypassSandbox: true`: the CLI needs the Hyperspace "
            "configuration, local state, and network access, which agy's "
            "terminal sandbox blocks."
        ),
        "substitution": (
            " (in agy, `$(...)` disables prefix matching for "
            "`command(hyperspace ...)` allow rules)"
        ),
    },
)


# The words of `hyperspace attach` for the sessions of agy.
WORDS = AttachWords(
    running="in tmux",
    ended_note="agy is stopped",
    ended="agy is stopped",
    a_session="an agy session",
    needs="agy or tmux",
    moves=False,
)


class Driver:
    """The driver part: agy TUIs in the driver's tmux server."""

    def __init__(self, hctx: HarnessContext) -> None:
        self.cfg = hctx.config
        self.agy: str = hctx.settings["bin"]
        self.args: list[str] = hctx.settings["args"]
        self.idle_stop: float = hctx.settings["idle_stop_minutes"] * 60.0
        self.plugin: bool = hctx.settings["plugin"]
        self.config_dir = Agy(agy=self.agy).config_dir
        self.close_job: Callable[[Context, str], None] | None = None
        self.close: Callable[[Context, str, float], str | None] | None = None

    def unavailable(self) -> str | None:
        return driver.unavailable(self.agy)

    def direct_unavailable(self) -> str | None:
        return self.unavailable()

    def make(self, ctx: Context, options: DriverOptions) -> driver.AgyDriver:
        cfg = self.cfg
        tmux = Tmux(
            tmux_config(config_mod.config_dir(), cfg.state_dir),
            os.environ.get(SOCKET_ENV) or SOCKET,
            drop=driver.NOT_INHERITED,
        )
        extra: dict[str, Any] = {}
        if options.max_sessions is not None:
            extra["max_sessions"] = options.max_sessions
        if options.launches is not None:
            extra["launches"] = options.launches
        if options.launcher:
            extra["idle_stop"] = self.idle_stop
        return driver.AgyDriver(
            ctx,
            cast(Agy, ctx.adapter),
            tmux,
            cfg.heartbeat_interval,
            agy_args=self.args,
            excluded=cfg.excludes,
            stay=options.stay,
            resume_held=options.resume_held,
            workspace=options.workspace,
            **extra,
        )

    def heartbeat(self, ctx: Context, session_id: str, event: str) -> None:
        # The hooks of agy send their own heartbeats.
        return


class Integration:
    def __init__(self, hctx: HarnessContext) -> None:
        self.agy: str = hctx.settings["bin"]
        self.state_dir = hctx.state_dir
        self.plugin: bool = hctx.settings["plugin"]

    def install(self, client: str, force: bool) -> str:
        return install.ensure(self.agy, self.state_dir, client, force=force)

    def check(self, client: str | None) -> bool:
        return install.check(self.agy, self.state_dir if self.plugin else None, client)


class Tail:
    def __init__(self, hctx: HarnessContext) -> None:
        pass

    def log(self, paths: Sequence[str]) -> str | None:
        return LOG if LOG in paths else None

    def prompts(self, data: bytes) -> int:
        return Agy.prompts(data)

    def format_tail(self, data: bytes, turns: int) -> str:
        return Agy.format_tail(data, turns)


def _trust(hctx: HarnessContext) -> AgyTrust:
    return AgyTrust(default_data_dir(), hctx.settings["bin"])


def _adapter(hctx: HarnessContext) -> Agy:
    return Agy(agy=hctx.settings["bin"], state_dir=hctx.state_dir)


HARNESS = Harness(
    api_version=API_VERSION,
    name=NAME,
    display_name="Antigravity CLI",
    prompt_aliases=("gemini", "antigravity"),
    # Each short name uses the first setting for its family in `agy models`.
    models={
        "neon": "gemini-4-neon-high",
        "carbon": "gemini-4-carbon-medium",
        "helium": "gemini-helium-high",
        "hydrogen": "gemini-4-hydrogen-high",
        "neon-low": "gemini-4-neon-low",
        "neon-medium": "gemini-4-neon-medium",
        "neon-high": "gemini-4-neon-high",
        "neon-xhigh": "gemini-4-neon-xhigh",
        "carbon-low": "gemini-4-carbon-low",
        "carbon-medium": "gemini-4-carbon-medium",
        "carbon-high": "gemini-4-carbon-high",
        "helium-low": "gemini-helium-low",
        "helium-medium": "gemini-helium-medium",
        "helium-high": "gemini-helium-high",
        "helium-xhigh": "gemini-helium-xhigh",
        "hydrogen-low": "gemini-4-hydrogen-low",
        "hydrogen-medium": "gemini-4-hydrogen-medium",
        "hydrogen-high": "gemini-4-hydrogen-high",
        "hydrogen-xhigh": "gemini-4-hydrogen-xhigh",
        "orchestrator-neon": "gemini-pro-orchestrator-neon",
        "orchestrator-carbon": "gemini-pro-orchestrator",
    },
    noun="agy",
    files=_adapter,
    settings=SETTINGS,
    session_vars=(SESSION_ENV,),
    current_session=current_session,
    statusline=lambda line: line.command("conversation_id", "terminal_width"),
    vocabulary=VOCABULARY,
    attach_words=WORDS,
    restorer=_adapter,
    hooks=hooks.Hooks,
    driver=Driver,
    integration=Integration,
    tail=Tail,
    search=search.Search,
    trust=_trust,
)
