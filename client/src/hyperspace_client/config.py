"""Client configuration: `$XDG_CONFIG_HOME/hyperspace/config.toml` and the
environment.

| Setting            | Environment               | config.toml          |
| ------------------ | ------------------------- | -------------------- |
| Server URL         | `HYPERSPACE_URL`          | `url` (no default)   |
| Token              | `HYPERSPACE_TOKEN`        |                      |
| Token file         | `HYPERSPACE_TOKEN_FILE`   | `token_file`         |
| Token cache time   |                           | `token_cache_ttl`    |
| Host name          | `HYPERSPACE_HOST`         | `host`               |
| Excluded cwds      |                           | `exclude_cwd`        |
| Session brief      |                           | `brief`              |
| Checkpoint seconds |                           | `checkpoint_interval`|
| Heartbeat seconds  |                           | `heartbeat_interval` |
| Launcher idle exit |                           | `launcher_idle_exit` |
| Claude Code binary | `HYPERSPACE_CLAUDE`       | `claude_bin`         |
| Runner resume args | `HYPERSPACE_LAUNCHER_CLAUDE_ARGS` (JSON) | `launcher_claude_args` |
| agy binary         | `HYPERSPACE_AGY`          | `agy_bin`            |
| agy options        | `HYPERSPACE_LAUNCHER_AGY_ARGS` (JSON) | `launcher_agy_args` |
| Launcher harnesses |                           | `harnesses`          |
| Resume process cap | `HYPERSPACE_LAUNCHER_MAX_SESSIONS` | `launcher_max_sessions` |
| Idle stop minutes  | `HYPERSPACE_IDLE_STOP_MINUTES` | `idle_stop_minutes` |
| agy idle stop min. | `HYPERSPACE_AGY_IDLE_STOP_MINUTES` | `agy_idle_stop_minutes` |
| agy plugin install | `HYPERSPACE_AGY_PLUGIN`   | `agy_plugin`         |
| Ways to reach host |                           | `reach`              |
| Remote attach      |                           | `[attach]`           |

With no token in the environment or a file, the token comes from the token
cache or the system keyring (see `credentials`).
"""

from __future__ import annotations

import fnmatch
import ipaddress
import json
import os
import re
import socket
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from hyperspace_client import credentials
from hyperspace_client.credentials import CredentialError, KeyringUse, TokenSource
from hyperspace_client.reach import (
    DEFAULT_SSH,
    DEFAULT_VIA,
    VIAS,
    HostOverride,
    Way,
    parse,
    parse_client,
    parse_ssh,
)
from hyperspace_protocol import (
    MAX_HEARTBEAT_INTERVAL,
    MIN_HEARTBEAT_INTERVAL,
    validate_host_name,
)


class ConfigError(Exception):
    """The client is not configured, or the configuration is not valid."""


def _xdg(name: str, default: str) -> Path:
    value = os.environ.get(name)
    return Path(value) if value else Path.home() / default


def config_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "hyperspace"


def state_dir() -> Path:
    return _xdg("XDG_STATE_HOME", ".local/state") / "hyperspace"


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def check_url(url: str) -> str:
    """Return `url` without a trailing slash. Raise unless it is https, or
    http to a loopback address."""
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return url.rstrip("/")
    if parts.scheme == "http" and parts.hostname and _is_loopback(parts.hostname):
        return url.rstrip("/")
    raise ConfigError(
        f"server URL must be https (or http to a loopback address): {url!r}"
    )


def default_host_name() -> str:
    """The system hostname, lowercased and cut to a valid host name."""
    name = socket.gethostname().split(".")[0].lower()
    name = re.sub(r"[^a-z0-9._-]", "-", name).lstrip("._-")[:64]
    return name or "host"


@dataclass
class Config:
    url: str | None = None
    token: str | None = field(default=None, repr=False)
    token_source: TokenSource | None = None
    token_cache_ttl: int = 86400
    keyring_use: KeyringUse = "cache-only"
    host: str = ""
    exclude_cwd: list[str] = field(default_factory=list[str])
    # True adds the session brief to the agent's context at each session start.
    brief: bool = True
    checkpoint_interval: float = 10.0
    heartbeat_interval: int = 60
    # Seconds with no live session before the launcher stops.
    launcher_idle_exit: float = 600.0
    claude_bin: str = "claude"
    # More Claude Code options for a runner's resumes, for example the model.
    launcher_claude_args: list[str] = field(default_factory=list[str])
    agy_bin: str = "agy"
    # More agy options for each start of agy.
    launcher_agy_args: list[str] = field(default_factory=list[str])
    # The harnesses that the launcher can run. None: all.
    harnesses: list[str] | None = None
    # True starts the launches of all hosts of the account, "own" starts only
    # the launches of this host, and False starts no launches.
    launches: bool | Literal["own"] = True
    # No resume while this many Claude Code processes run on the host.
    launcher_max_sessions: int = 10
    # The launcher stops the idle process of a `ready` or `waiting` session
    # after this many minutes. 0 turns these stops off.
    idle_stop_minutes: int = 65
    # The same for the managed agy TUIs. The cache of agy does not depend on
    # the process, so a stop costs no cache (see the agy plugin spec).
    agy_idle_stop_minutes: int = 10
    # True: the launcher installs and updates the agy plugin.
    agy_plugin: bool = True
    # The ways to reach this host that it advertises. None: found at
    # registration (see `reach.detect`).
    reach: list[Way] | None = None
    # `[attach]`: the kinds of ways that this client uses, in this sequence.
    attach_via: list[str] = field(default_factory=lambda: list(DEFAULT_VIA))
    attach_kube_context: str | None = None
    # The command that runs ssh: a program and its first arguments.
    attach_ssh: tuple[str, ...] = DEFAULT_SSH
    attach_hosts: dict[str, HostOverride] = field(
        default_factory=dict[str, HostOverride]
    )
    # The most `done` sessions that the attach list shows below the open
    # sessions. 0 shows none.
    attach_recent_done: int = 10
    state_dir: Path = field(default_factory=state_dir)
    # Names from `REMOVED_OPTIONS` that config.toml contains. The client
    # ignores their values.
    removed_options: list[str] = field(default_factory=list[str])

    def excludes(self, workspace: str) -> bool:
        """True if `exclude_cwd` excludes the workspace."""
        return any(fnmatch.fnmatch(workspace, pattern) for pattern in self.exclude_cwd)

    def require_server(self) -> tuple[str, str]:
        """Return (url, token). Raise `ConfigError` if either is missing."""
        if not self.url:
            raise ConfigError(
                "no server URL: set HYPERSPACE_URL or `url` in "
                f"{config_dir() / 'config.toml'}"
            )
        if not self.token:
            try:
                found = credentials.find(
                    self.url,
                    self.state_dir,
                    self.token_cache_ttl,
                    self.keyring_use,
                )
            except CredentialError as exc:
                raise ConfigError(f"no token: {exc}") from None
            if found is None:
                raise ConfigError(
                    "no token: run `hyperspace login`, or set HYPERSPACE_TOKEN, "
                    "HYPERSPACE_TOKEN_FILE, or `token_file` in "
                    f"{config_dir() / 'config.toml'}"
                )
            token, self.token_source = found
            where = "the token cache" if self.token_source == "cache" else "the keyring"
            self.token = check_token(token, where)
            return self.url, token
        return self.url, self.token


# The variables of a Claude Code session that runs this command. The resumed
# session must not get them, or `hyperspace status` would act on the wrong
# session.
SESSION_VARS = (
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_JOB_DIR",
    "ANTIGRAVITY_CONVERSATION_ID",
)

# Names that a config.toml for an older client can contain. A hook must not
# fail because of them, so `load` ignores their values and records the names
# in `Config.removed_options`. The launcher writes a warning at its start (see
# "The environment of a resume" in the spec).
REMOVED_OPTIONS = ("launcher_env", "launcher_secret_env", "host_kind")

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
# The harnesses that a launcher can run (see the agy sessions spec).
HARNESSES = ("claude-code", "agy")


def check_agy_args(value: object) -> list[str]:
    """The launcher's extra agy options: a list of strings with no option
    that the driver sets itself."""
    if not isinstance(value, list) or not all(
        isinstance(a, str) and a and "\0" not in a for a in value
    ):
        raise ConfigError("launcher_agy_args must be a list of non-empty strings")
    args = cast(list[str], value)
    for arg in args:
        if arg == "--" or arg.split("=", 1)[0] in _AGY_OWNS:
            raise ConfigError(f"launcher_agy_args cannot contain {arg}")
    return args


def check_claude_args(value: object) -> list[str]:
    """The launcher's extra Claude Code options: a list of strings with no
    option that the launcher sets itself, and whose last option does not
    take a list of values."""
    if not isinstance(value, list) or not all(
        isinstance(a, str) and a and "\0" not in a for a in value
    ):
        raise ConfigError("launcher_claude_args must be a list of non-empty strings")
    args = cast(list[str], value)
    for arg in args:
        # A bare "--" ends the options, and a group of short options such as
        # "-pc" can hide a denied option, so permit neither.
        short_group = arg.startswith("-") and not arg.startswith("--") and len(arg) > 2
        if arg == "--" or short_group or arg.split("=", 1)[0] in _LAUNCHER_OWNS:
            raise ConfigError(f"launcher_claude_args cannot contain {arg}")
    last = next((a for a in reversed(args) if a.startswith("-")), "")
    name = last.split("=", 1)[0]
    if name in _VARIADIC:
        raise ConfigError(
            f"the last option of launcher_claude_args cannot be {name}, because "
            "it would also take the launcher's first message as a value: put an "
            "option that takes no list of values after it"
        )
    return args


def check_token(token: str, where: str) -> str:
    """Return `token`. Raise unless it has only visible ASCII characters,
    because another character makes each request fail."""
    if not all("!" <= c <= "~" for c in token):
        raise ConfigError(
            f"the token from {where} contains a space, a control character, "
            "or a character that is not ASCII"
        )
    return token


_BOOLS = {"true": True, "1": True, "false": False, "0": False}


def _minutes(value: object, name: str) -> int:
    """A number of minutes from config.toml or the environment."""
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ConfigError(f"{name} must be a whole number >= 0")
    return value


def _read_token(path: Path) -> str:
    try:
        token = path.expanduser().read_text().strip()
    except OSError as exc:
        raise ConfigError(f"cannot read the token file {path}: {exc}") from None
    if not token:
        raise ConfigError(f"the token file {path} is empty")
    return check_token(token, f"the token file {path}")


def _ways(value: object, where: str, trusted: bool) -> list[Way]:
    if not isinstance(value, list):
        raise ConfigError(f"{where} must be a list of tables")
    out: list[Way] = []
    for i, entry in enumerate(cast(list[object], value)):
        way = parse(entry, trusted)
        if way is None:
            raise ConfigError(f"{where}[{i}] is not a valid way to reach a host")
        out.append(way)
    return out


def _load_attach(cfg: Config, attach: object) -> None:
    if not isinstance(attach, dict):
        raise ConfigError("attach must be a table")
    table = cast(dict[str, object], attach)
    via = table.get("via", DEFAULT_VIA)
    if not isinstance(via, list) or any(v not in VIAS for v in cast(list[object], via)):
        raise ConfigError(f"attach.via must be a list of {', '.join(VIAS)}")
    cfg.attach_via = [str(v) for v in cast(list[object], via)]
    context = table.get("kube_context")
    if context is not None and (not isinstance(context, str) or not context):
        raise ConfigError("attach.kube_context must be a context name")
    cfg.attach_kube_context = context
    if "ssh" in table:
        cfg.attach_ssh = _ssh(table["ssh"], "attach.ssh")
    recent = table.get("recent_done", cfg.attach_recent_done)
    if not isinstance(recent, int) or isinstance(recent, bool) or recent < 0:
        raise ConfigError("attach.recent_done must be a whole number >= 0")
    cfg.attach_recent_done = recent
    hosts = table.get("hosts", {})
    if not isinstance(hosts, dict):
        raise ConfigError("attach.hosts must be a table")
    for name, value in cast(dict[str, object], hosts).items():
        where = f"attach.hosts.{name}"
        if not isinstance(value, dict):
            raise ConfigError(f"{where} must be a table")
        host = cast(dict[str, object], value)
        reach = None
        if "reach" in host:
            reach = tuple(_ways(host["reach"], f"{where}.reach", trusted=True))
        client = None
        if "client" in host:
            client = parse_client(host["client"], trusted=True)
            if client is None:
                raise ConfigError(f"{where}.client must be an absolute path")
        ssh = _ssh(host["ssh"], f"{where}.ssh") if "ssh" in host else None
        cfg.attach_hosts[name] = HostOverride(reach, client, ssh)


def _ssh(value: object, where: str) -> tuple[str, ...]:
    ssh = parse_ssh(value)
    if ssh is None:
        raise ConfigError(
            f"{where} must be a program, or a list of a program and its arguments"
        )
    return ssh


def load(env: dict[str, str] | None = None, path: Path | None = None) -> Config:
    env = dict(os.environ) if env is None else env
    path = path or Path(env.get("HYPERSPACE_CONFIG") or config_dir() / "config.toml")
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path}: {exc}") from None
    cfg = Config()
    url = env.get("HYPERSPACE_URL") or data.get("url")
    if url:
        cfg.url = check_url(str(url))
    if env.get("HYPERSPACE_TOKEN"):
        cfg.token = check_token(env["HYPERSPACE_TOKEN"].strip(), "HYPERSPACE_TOKEN")
        cfg.token_source = "environment"
    else:
        token_file = env.get("HYPERSPACE_TOKEN_FILE") or data.get("token_file")
        if token_file:
            cfg.token = _read_token(Path(str(token_file)))
            cfg.token_source = "file"
        elif (config_dir() / "token").exists():
            cfg.token = _read_token(config_dir() / "token")
            cfg.token_source = "file"
    host = env.get("HYPERSPACE_HOST") or data.get("host") or default_host_name()
    try:
        cfg.host = validate_host_name(str(host))
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    excludes = data.get("exclude_cwd", [])
    if not isinstance(excludes, list):
        raise ConfigError("exclude_cwd must be a list of glob patterns")
    cfg.exclude_cwd = [str(e) for e in excludes]  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    brief = data.get("brief", True)
    if not isinstance(brief, bool):
        raise ConfigError("brief must be true or false")
    cfg.brief = brief
    interval = data.get("checkpoint_interval", 10.0)
    if not isinstance(interval, int | float) or interval < 1:
        raise ConfigError("checkpoint_interval must be a number of seconds >= 1")
    cfg.checkpoint_interval = float(interval)
    beat = data.get("heartbeat_interval", 60)
    if (
        not isinstance(beat, int)
        or isinstance(beat, bool)
        or not MIN_HEARTBEAT_INTERVAL <= beat <= MAX_HEARTBEAT_INTERVAL
    ):
        raise ConfigError(
            f"heartbeat_interval must be a whole number of seconds from "
            f"{MIN_HEARTBEAT_INTERVAL} to {MAX_HEARTBEAT_INTERVAL}"
        )
    launches = data.get("launches", True)
    if not isinstance(launches, bool) and launches != "own":
        raise ConfigError('launches must be true, false or "own"')
    cfg.launches = launches
    cfg.heartbeat_interval = beat
    idle = data.get("launcher_idle_exit", 600.0)
    if not isinstance(idle, int | float) or isinstance(idle, bool) or idle < 60:
        raise ConfigError("launcher_idle_exit must be a number of seconds >= 60")
    cfg.launcher_idle_exit = float(idle)
    cfg.claude_bin = str(
        env.get("HYPERSPACE_CLAUDE") or data.get("claude_bin") or "claude"
    )
    raw_args = env.get("HYPERSPACE_LAUNCHER_CLAUDE_ARGS")
    if raw_args:
        try:
            claude_args: object = json.loads(raw_args)
        except ValueError:
            raise ConfigError(
                "HYPERSPACE_LAUNCHER_CLAUDE_ARGS must be a JSON list of strings"
            ) from None
    else:
        claude_args = data.get("launcher_claude_args", [])
    cfg.launcher_claude_args = check_claude_args(claude_args)
    cfg.agy_bin = str(env.get("HYPERSPACE_AGY") or data.get("agy_bin") or "agy")
    raw_agy = env.get("HYPERSPACE_LAUNCHER_AGY_ARGS")
    if raw_agy:
        try:
            agy_args: object = json.loads(raw_agy)
        except ValueError:
            raise ConfigError(
                "HYPERSPACE_LAUNCHER_AGY_ARGS must be a JSON list of strings"
            ) from None
    else:
        agy_args = data.get("launcher_agy_args", [])
    cfg.launcher_agy_args = check_agy_args(agy_args)
    if "harnesses" in data:
        names: object = data["harnesses"]
        if not isinstance(names, list) or not all(
            n in HARNESSES for n in cast(list[object], names)
        ):
            raise ConfigError(
                f"harnesses must be a list of names from {', '.join(HARNESSES)}"
            )
        cfg.harnesses = [str(n) for n in cast(list[object], names)]
    cap: object = env.get("HYPERSPACE_LAUNCHER_MAX_SESSIONS") or data.get(
        "launcher_max_sessions", 10
    )
    if isinstance(cap, str) and cap.isdigit():
        cap = int(cap)
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
        raise ConfigError("launcher_max_sessions must be a whole number >= 1")
    cfg.launcher_max_sessions = cap
    cfg.idle_stop_minutes = _minutes(
        env.get("HYPERSPACE_IDLE_STOP_MINUTES") or data.get("idle_stop_minutes", 65),
        "idle_stop_minutes",
    )
    cfg.agy_idle_stop_minutes = _minutes(
        env.get("HYPERSPACE_AGY_IDLE_STOP_MINUTES")
        or data.get("agy_idle_stop_minutes", 10),
        "agy_idle_stop_minutes",
    )
    plugin: object = data.get("agy_plugin", True)
    flag = env.get("HYPERSPACE_AGY_PLUGIN")
    if flag:
        if flag.lower() not in _BOOLS:
            raise ConfigError("HYPERSPACE_AGY_PLUGIN must be true or false")
        plugin = _BOOLS[flag.lower()]
    if not isinstance(plugin, bool):
        raise ConfigError("agy_plugin must be true or false")
    cfg.agy_plugin = plugin
    cfg.removed_options = [n for n in REMOVED_OPTIONS if n in data]
    if "reach" in data:
        cfg.reach = _ways(data["reach"], "reach", trusted=False)
    _load_attach(cfg, data.get("attach", {}))
    ttl = data.get("token_cache_ttl", 86400)
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 60:
        raise ConfigError("token_cache_ttl must be a whole number of seconds >= 60")
    cfg.token_cache_ttl = ttl
    if env.get("XDG_STATE_HOME"):
        cfg.state_dir = Path(env["XDG_STATE_HOME"]) / "hyperspace"
    return cfg
