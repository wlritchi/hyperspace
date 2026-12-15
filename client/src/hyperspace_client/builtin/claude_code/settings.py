"""The settings of the built-in plugin for Claude Code: `[harness.claude-code]`
of config.toml. See "Settings" in the harness plugins spec."""

from __future__ import annotations

from typing import cast

from hyperspace_client.harness_api import ConfigError, Setting

# The launcher sets these itself. Another value of one of them would resume
# the wrong session, fork a copy, or start a headless turn.
_LAUNCHER_OWNS = frozenset(
    {
        "--name",
        "--bg",
        "--background",
        "--resume",
        "-r",
        "--continue",
        "-c",
        "--fork-session",
        "--session-id",
        "--print",
        "-p",
    }
)
# The Claude Code options (2.1.301) that take all the arguments after them
# up to the next option, also in the `--option=value` form. `claude --bg`
# puts the options of a job before its first message, so such an option as
# the last option of the list takes the message as one of its values, and
# the job fails before it starts. `--plugin-dir` takes one value in 2.1.301,
# but it is in the set because other versions can take a list.
_VARIADIC = frozenset(
    {
        "--add-dir",
        "--plugin-dir",
        "--allowedTools",
        "--allowed-tools",
        "--betas",
        "--channels",
        "--dangerously-load-development-channels",
        "--disallowedTools",
        "--disallowed-tools",
        "--file",
        "--mcp-config",
        "--tools",
    }
)


def check_claude_args(value: object, name: str = "launcher_claude_args") -> list[str]:
    """The launcher's extra Claude Code options: a list of strings with no
    option that the launcher sets itself, and whose last option does not
    take a list of values."""
    if not isinstance(value, list) or not all(
        isinstance(a, str) and a and "\0" not in a for a in value
    ):
        raise ConfigError(f"{name} must be a list of non-empty strings")
    args = cast(list[str], value)
    for arg in args:
        # A bare "--" ends the options, and a group of short options such as
        # "-pc" can hide a denied option, so permit neither.
        short_group = arg.startswith("-") and not arg.startswith("--") and len(arg) > 2
        if arg == "--" or short_group or arg.split("=", 1)[0] in _LAUNCHER_OWNS:
            raise ConfigError(f"{name} cannot contain {arg}")
    last = next((a for a in reversed(args) if a.startswith("-")), "")
    last = last.split("=", 1)[0]
    if last in _VARIADIC:
        raise ConfigError(
            f"the last option of {name} cannot be {last}, because "
            "it would also take the launcher's first message as a value: put an "
            "option that takes no list of values after it"
        )
    return args


SETTINGS = (
    Setting(
        "bin",
        "text",
        "claude",
        aliases=("claude_bin",),
        env_aliases=("HYPERSPACE_CLAUDE",),
    ),
    # More Claude Code options for each start, for example the model.
    Setting(
        "args",
        "list",
        [],
        check=check_claude_args,
        aliases=("launcher_claude_args",),
        env_aliases=("HYPERSPACE_LAUNCHER_CLAUDE_ARGS",),
    ),
    # The launcher stops the idle process of a `ready` or `waiting` session
    # after this many minutes. 0 turns these stops off.
    Setting(
        "idle_stop_minutes",
        "minutes",
        65,
        aliases=("idle_stop_minutes",),
        env_aliases=("HYPERSPACE_IDLE_STOP_MINUTES",),
    ),
)
