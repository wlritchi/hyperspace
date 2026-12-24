"""The install and update of the Hyperspace plugin of Codex, and the trust
of its hooks. See "Install and trust" in "The Codex plugin" of the harness
plugins spec.

Codex installs a plugin only from a marketplace (X-18). The install copies
the plugin's files to `<state dir>/codex-plugin/`, with the skills, the
version and the path of the CLI, and writes a marketplace manifest next to
them. Then it runs `codex plugin marketplace add` on that directory and
`codex plugin add hyperspace@hyperspace`, which copies the plugin into
`$CODEX_HOME/plugins/cache/`.

Codex runs a hook only after the user trusts it (X-17). The user decided
that the install of the plugin is the consent to its hooks, also after an
update. Thus the install asks a `codex app-server` process for the hooks
(`hooks/list`), and writes the current hash of each hook of the Hyperspace
plugin to `[hooks.state."<key>"]` of `config.toml`. If the daemon runs, the
install asks it to reload the config for the threads it has loaded.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import tomlkit
from tomlkit.items import Table

from hyperspace_client.harness_api import (
    child_env,
    cli_path,
    plugin_version,
    render_skills,
)
from hyperspace_harness_codex import rpc

log = logging.getLogger("hyperspace")

NAME = "hyperspace"
MARKETPLACE = "hyperspace"
PLUGIN_ID = f"{NAME}@{MARKETPLACE}"
SOURCE = Path(__file__).parent / "codex_plugin"
# The directory of the staged marketplace in the state directory.
STAGE = "codex-plugin"
MANIFEST = Path(".codex-plugin") / "plugin.json"
MARKETPLACE_MANIFEST = Path(".agents") / "plugins" / "marketplace.json"
CLI_PATH = Path("hooks") / "cli-path"
CONFIG = "config.toml"
_TIMEOUT = 120.0


@dataclass(frozen=True)
class Codex:
    """The Codex program and its home."""

    bin: str
    home: Path

    def env(self) -> dict[str, str]:
        return child_env({"CODEX_HOME": str(self.home)})

    def run(self, *args: str) -> str:
        """Run `codex <args>`, and return its stdout. Raise OSError if it
        fails."""
        what = " ".join(("codex", *args[:2]))
        try:
            done = subprocess.run(
                [self.bin, *args],
                check=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_TIMEOUT,
                env=self.env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"{what}: {exc}") from None
        if done.returncode != 0:
            out = (done.stderr or done.stdout).strip()
            raise OSError(f"{what}: {out or done.returncode}")
        return done.stdout


def version(client: str, skills: dict[str, str]) -> str:
    """The plugin version for the client version `client`: a hash of the
    plugin's files and of the rendered skills follows it."""
    digest = hashlib.sha256(json.dumps(skills, sort_keys=True).encode())
    return f"{plugin_version(client, SOURCE)}.{digest.hexdigest()[:8]}"


@dataclass(frozen=True)
class Installed:
    version: str | None
    enabled: bool


def installed(codex: Codex) -> Installed | None:
    """The installed Hyperspace plugin, from `codex plugin list --json`.
    None if it is not installed. Raises OSError if Codex fails."""
    out = codex.run("plugin", "list", "--json", "--marketplace", MARKETPLACE)
    try:
        body = json.loads(out)
    except ValueError as exc:
        raise OSError(f"codex plugin list: {exc}") from None
    found = body.get("installed") if isinstance(body, dict) else None
    if not isinstance(found, list):
        raise OSError("codex plugin list: no list of installed plugins")
    for plugin in cast(list[Any], found):
        if isinstance(plugin, dict):
            plugin = cast(dict[str, Any], plugin)
            if plugin.get("pluginId") == PLUGIN_ID:
                got = plugin.get("version")
                return Installed(
                    got if isinstance(got, str) else None,
                    plugin.get("enabled") is not False,
                )
    return None


def stage(state_dir: Path, ver: str, cli: str | None, skills: dict[str, str]) -> Path:
    """Write the marketplace with the plugin to `<state dir>/codex-plugin/`,
    and return its directory."""
    root = state_dir / STAGE
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    dest = root / NAME
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(SOURCE, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name, text in skills.items():
        path = dest / "skills" / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    manifest = dest / MANIFEST
    body = json.loads(manifest.read_text())
    body["version"] = ver
    manifest.write_text(json.dumps(body, indent=2) + "\n")
    if cli:
        (dest / CLI_PATH).write_text(cli + "\n")
    market = root / MARKETPLACE_MANIFEST
    market.parent.mkdir(parents=True, exist_ok=True)
    market.write_text(
        json.dumps(
            {
                "name": MARKETPLACE,
                "interface": {"displayName": "Hyperspace"},
                "plugins": [
                    {
                        "name": NAME,
                        "source": {"source": "local", "path": f"./{NAME}"},
                        "policy": {
                            "installation": "AVAILABLE",
                            "authentication": "ON_INSTALL",
                        },
                        "category": "Productivity",
                    }
                ],
            },
            indent=2,
        )
        + "\n"
    )
    return root


def trust(codex: Codex) -> int:
    """Trust the current hash of each hook of the Hyperspace plugin. Return
    the number of hooks whose trust changed. Raises OSError if Codex
    fails."""
    with rpc.stdio(codex.bin, codex.env()) as client:
        hooks = client.hooks_list([str(Path.home())])
    found: dict[str, str] = {}
    for hook in hooks:
        key, current = hook.get("key"), hook.get("currentHash")
        if hook.get("pluginId") != PLUGIN_ID:
            continue
        if not isinstance(key, str) or not isinstance(current, str):
            continue
        if hook.get("trustStatus") != "trusted":
            found[key] = current
    if not hooks or not any(h.get("pluginId") == PLUGIN_ID for h in hooks):
        raise OSError("codex hooks/list: the Hyperspace plugin has no hooks")
    if found:
        write_trust(codex.home / CONFIG, found)
    return len(found)


def write_trust(config: Path, hashes: dict[str, str]) -> None:
    """Write `[hooks.state."<key>"]` for each hook key of `hashes` to the
    Codex config file `config`. Keep all other content and comments. The
    current hash of a plugin hook is `<declaration hash>/<content hash>`,
    and Codex keeps its two parts in two keys."""
    try:
        text = config.read_text()
    except FileNotFoundError:
        text = ""
    doc = tomlkit.parse(text)
    hooks = doc.get("hooks")
    if hooks is None:
        hooks = tomlkit.table(is_super_table=True)
        doc["hooks"] = hooks
    if not isinstance(hooks, Table):
        raise OSError(f"{config}: hooks is not a table")
    state = hooks.get("state")
    if state is None:
        state = tomlkit.table(is_super_table=True)
        hooks["state"] = state
    if not isinstance(state, Table):
        raise OSError(f"{config}: hooks.state is not a table")
    for key, current in hashes.items():
        declaration, _, content = current.partition("/")
        entry = state.get(key)
        if not isinstance(entry, Table):
            entry = tomlkit.table()
            state[key] = entry
        entry["trusted_hash"] = declaration
        if content:
            entry["trusted_content_hash"] = content
        elif "trusted_content_hash" in entry:
            del entry["trusted_content_hash"]
    _write_atomic(config, tomlkit.dumps(doc))  # pyright: ignore[reportUnknownMemberType]


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _reload_daemon(home: Path) -> None:
    """Loaded threads can keep the old content hash after a plugin update.
    The install also works without a daemon. Do not start one here."""
    try:
        if rpc.socket_path(home).exists():
            with rpc.connect(home) as client:
                client.reload_user_config()
    except OSError as exc:
        log.warning("codex: could not reload the daemon's config: %s", exc)


def ensure(codex: Codex, state_dir: Path, client: str, force: bool = False) -> str:
    """Install the plugin if it is absent or has another version, and trust
    its hooks. With no `force`, keep a plugin that the user disabled. Return
    what was done. Raises OSError if Codex fails."""
    skills = render_skills()
    want = version(client, skills)
    found = installed(codex)
    if found is not None and not found.enabled and not force:
        return "disabled by the user; not updated"
    reinstall = force or found is None or found.version != want
    if reinstall:
        root = stage(state_dir, want, cli_path(), skills)
        codex.run("plugin", "marketplace", "add", str(root))
        codex.run("plugin", "add", PLUGIN_ID)
    changed = trust(codex)
    result = f"installed {want}" if reinstall else f"{want} is installed"
    if reinstall or changed:
        _reload_daemon(codex.home)
        result += f"; trusted {changed} hooks"
    return result


def check(codex: Codex, state_dir: Path | None, client: str | None) -> bool:
    """Install or update the plugin for client version `client`, if neither
    `state_dir` nor `client` is None. Return True if the plugin is installed
    and enabled."""
    found = installed(codex)
    if state_dir is not None and client is not None:
        want = version(client, render_skills())
        if found is None or (found.enabled and found.version != want):
            log.info("codex: plugin: %s", ensure(codex, state_dir, client))
            found = installed(codex)
    return found is not None and found.enabled
