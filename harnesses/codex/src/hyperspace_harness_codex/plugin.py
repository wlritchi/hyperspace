"""The parts of the Codex plugin. See "The Codex plugin" in the harness
plugins spec."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from hyperspace_client.harness_api import (
    API_VERSION,
    AttachWords,
    Current,
    Harness,
    HarnessContext,
    Setting,
    Vocabulary,
)
from hyperspace_harness_codex import driver, install, rollout, search, statusline
from hyperspace_harness_codex.files import LOGS, NAME, default_home
from hyperspace_harness_codex.hooks import ASK_TOOL, Hooks
from hyperspace_harness_codex.restore import CodexRestorer
from hyperspace_harness_codex.trust import CodexTrust

# The variables of a thread that Codex gives the commands of the agent
# (X-15). `CODEX_TOOL_CALL_ID` shows that Codex started the command itself.
THREAD_VAR = "CODEX_THREAD_ID"
TOOL_CALL_VAR = "CODEX_TOOL_CALL_ID"
SESSION_VARS = (THREAD_VAR, "CODEX_SESSION_ID", TOOL_CALL_VAR)

SETTINGS = (
    Setting("bin", "text", "codex"),
    # More options of the Codex TUI, for each attach.
    Setting("args", "list", [], check=driver.check_args),
    # The Codex home. "": `$CODEX_HOME`, else `~/.codex`.
    Setting("home", "text", ""),
    # True: the launcher installs and updates the Codex plugin.
    Setting("plugin", "flag", True),
)

_SANDBOX = (
    "In Codex, run each `hyperspace` command alone with default permissions first. "
    "Start with `hyperspace` and omit `sandbox_permissions` so an existing "
    "allow rule can match even outside a project. Avoid shell wrappers, "
    "pipes, redirects, heredocs and command substitution. Only if the sandbox "
    "blocks access to configuration, state or the network and Codex permits "
    'escalation, retry with `sandbox_permissions: "require_escalated"`. '
    "Respect Hyperspace permission errors."
)
_LAUNCH = (
    "In Codex, write the brief to a private temporary UTF-8 file in a "
    "separate step. Run this command alone with default permissions. "
    "Remove the file after the launch.\n\n"
    "`hyperspace launch --wait --name '<short task name>' "
    "--workspace '<repository root>' --brief-file '<path to brief>'`\n\n"
    "If an older CLI lacks `--brief-file`, pass the brief as one shell-quoted "
    "argument. The stdin example below is for other harnesses only."
)

# The words of the session brief and of the skills.
VOCABULARY = Vocabulary(
    ask_tool=ASK_TOOL,
    skill_verb="read",
    local_events="this Codex thread (a background command or a subagent)",
    brief_lines=(
        _SANDBOX,
        "For `hyperspace launch`, write the brief separately and use `--brief-file PATH`.",
    ),
    skill_notes={
        "sandbox": _SANDBOX,
        "launch_sandbox": _SANDBOX,
        "launch_example": _LAUNCH,
    },
)

# The words of `hyperspace attach` for the sessions of Codex.
WORDS = AttachWords(
    running="loaded",
    no_process="not loaded",
    terminal=(
        "{sid} is loaded by a Codex process outside the daemon (pid {pid}); "
        "attach cannot connect to it"
    ),
    ended_note="Codex keeps no thread",
    ended="Codex keeps no thread for it",
    a_session="a Codex session",
    needs="codex",
    moves=True,
)


def current_session(env: Mapping[str, str]) -> Current | None:
    """The thread of the agent that runs this command. Codex sets
    `CODEX_TOOL_CALL_ID` for each command of the agent, so the result is
    direct."""
    sid = env.get(THREAD_VAR)
    if not sid:
        return None
    return Current(sid, THREAD_VAR, direct=bool(env.get(TOOL_CALL_VAR)))


def home(hctx: HarnessContext) -> Path:
    found: str = hctx.settings.get("home") or ""
    return Path(found).expanduser() if found else default_home()


def _trust(hctx: HarnessContext) -> CodexTrust:
    return CodexTrust(home(hctx), hctx.settings["bin"])


def _files(hctx: HarnessContext) -> CodexRestorer:
    """The adapter, which is also the restorer: the sync moves a copy
    aside after a lost lease."""
    return CodexRestorer(home(hctx), hctx.settings["bin"], hctx.settings["args"])


def _driver(hctx: HarnessContext) -> driver.DriverPart:
    return driver.DriverPart(hctx, home(hctx))


class Integration:
    def __init__(self, hctx: HarnessContext) -> None:
        self.codex = install.Codex(hctx.settings["bin"], home(hctx))
        self.state_dir = hctx.state_dir
        self.plugin: bool = hctx.settings["plugin"]

    def install(self, client: str, force: bool) -> str:
        return install.ensure(self.codex, self.state_dir, client, force=force)

    def check(self, client: str | None) -> bool:
        return install.check(
            self.codex, self.state_dir if self.plugin else None, client
        )


class Tail:
    def __init__(self, hctx: HarnessContext) -> None:
        pass

    def log(self, paths: Sequence[str]) -> str | None:
        """The newest rollout: its name starts with its local time."""
        logs = [p for p in paths if p.startswith(f"{LOGS}/")]
        return max(logs) if logs else None

    def prompts(self, data: bytes) -> int:
        return sum(1 for m in rollout.messages(data) if m.role == "user")

    def format_tail(self, data: bytes, turns: int) -> str:
        found = rollout.messages(data)
        starts = [i for i, m in enumerate(found) if m.role == "user"]
        first = starts[-turns] if 0 < turns <= len(starts) else 0
        lines: list[str] = []
        for m in found[first:]:
            if m.role == "user":
                lines += ["", "> user", m.text]
            elif m.text:
                lines += ["", m.text]
        return "\n".join(lines).strip("\n")


HARNESS = Harness(
    api_version=API_VERSION,
    name=NAME,
    display_name="Codex CLI",
    models={"astra": "gpt-6.3-astra"},
    noun="codex",
    files=_files,
    restorer=_files,
    settings=SETTINGS,
    session_vars=SESSION_VARS,
    current_session=current_session,
    statusline=statusline.serve,
    vocabulary=VOCABULARY,
    attach_words=WORDS,
    hooks=Hooks,
    driver=_driver,
    integration=Integration,
    tail=Tail,
    search=search.Search,
    trust=_trust,
)
