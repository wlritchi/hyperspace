"""The settings of the built-in plugin for agy: `[harness.agy]` of
config.toml. See "Settings" in the harness plugins spec."""

from __future__ import annotations

from typing import cast

from hyperspace_client.harness_api import ConfigError, Setting

# The agy options (1.5.22) that the driver sets itself, or that start a
# session that is not a TUI.
_AGY_OWNS = frozenset(
    {
        "--conversation",
        "-r",
        "--resume",
        "--continue",
        "-c",
        "-i",
        "--prompt-interactive",
        "-p",
        "--print",
        "--prompt",
        "--remote-agent",
    }
)


def check_agy_args(value: object, name: str = "launcher_agy_args") -> list[str]:
    """The launcher's extra agy options: a list of strings with no option
    that the driver sets itself."""
    if not isinstance(value, list) or not all(
        isinstance(a, str) and a and "\0" not in a for a in value
    ):
        raise ConfigError(f"{name} must be a list of non-empty strings")
    args = cast(list[str], value)
    for arg in args:
        if arg == "--" or arg.split("=", 1)[0] in _AGY_OWNS:
            raise ConfigError(f"{name} cannot contain {arg}")
    return args


SETTINGS = (
    Setting(
        "bin", "text", "agy", aliases=("agy_bin",), env_aliases=("HYPERSPACE_AGY",)
    ),
    # More agy options for each start of agy.
    Setting(
        "args",
        "list",
        [],
        check=check_agy_args,
        aliases=("launcher_agy_args",),
        env_aliases=("HYPERSPACE_LAUNCHER_AGY_ARGS",),
    ),
    # The launcher stops the managed TUI of a `ready` or `waiting` session
    # after this many minutes. The cache of agy does not depend on the
    # process, so a stop costs no cache (see the agy plugin spec).
    Setting(
        "idle_stop_minutes",
        "minutes",
        10,
        aliases=("agy_idle_stop_minutes",),
        env_aliases=("HYPERSPACE_AGY_IDLE_STOP_MINUTES",),
    ),
    # True: the launcher installs and updates the agy plugin.
    Setting(
        "plugin",
        "flag",
        True,
        aliases=("agy_plugin",),
        env_aliases=("HYPERSPACE_AGY_PLUGIN",),
    ),
)
