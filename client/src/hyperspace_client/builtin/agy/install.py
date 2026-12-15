"""The install and update of the Hyperspace plugin of agy. See "Install and
update" in the agy plugin spec.

The plugin's files are in the client package (`agy_plugin/`). Its version is
the client version plus a short hash of the files, so that each client, and
each change of a dev install, has its own version. The install copies the
files to the state directory, with the version and the path of the CLI, and
runs `agy plugin install` on that copy.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("hyperspace")

NAME = "hyperspace"
SOURCE = Path(__file__).parent / "agy_plugin"
# The file in the installed plugin with the path of the CLI, for a hook
# environment with no `hyperspace` on the PATH.
CLI_PATH = Path("hooks") / "cli-path"
_MANIFEST = Path(".antigravity-plugin") / "plugin.json"
_TIMEOUT = 60.0


def version(client: str, source: Path = SOURCE) -> str:
    """The plugin version for the client version `client`. A dev client
    version can have a `+` part already; agy reads the version as text."""
    digest = hashlib.sha256()
    for path in sorted(p for p in source.rglob("*") if p.is_file()):
        if "__pycache__" in path.parts:
            continue
        digest.update(str(path.relative_to(source)).encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    sep = "." if "+" in client else "+"
    return f"{client}{sep}{digest.hexdigest()[:8]}"


@dataclass(frozen=True)
class Installed:
    version: str | None
    enabled: bool


def installed(agy: str) -> Installed | None:
    """The installed Hyperspace plugin, from `agy plugin list --json`. None
    if it is not installed. Raises OSError if agy fails."""
    try:
        done = subprocess.run(
            [agy, "plugin", "list", "--json"],
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"agy plugin list: {exc}") from None
    if done.returncode != 0:
        raise OSError(f"agy plugin list: {done.stderr.strip() or done.returncode}")
    try:
        plugins = json.loads(done.stdout)
    except ValueError as exc:
        raise OSError(f"agy plugin list: {exc}") from None
    if not isinstance(plugins, list):
        raise OSError("agy plugin list: not a list")
    for plugin in plugins:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(plugin, dict) and plugin.get("name") == NAME:  # pyright: ignore[reportUnknownMemberType]
            found = plugin.get("version")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            return Installed(
                found if isinstance(found, str) else None,
                plugin.get("enabled") is not False,  # pyright: ignore[reportUnknownMemberType]
            )
    return None


def cli_path() -> str | None:
    """The absolute path of the running CLI, for the hook script."""
    found = shutil.which("hyperspace")
    if found:
        return os.path.realpath(found)
    arg = sys.argv[0] if sys.argv else ""
    if os.path.isabs(arg) and os.path.basename(arg) == "hyperspace":
        return arg
    return None


def stage(state_dir: Path, plugin_version: str, cli: str | None) -> Path:
    """Copy the plugin to `<state dir>/agy-plugin/hyperspace/`, with the
    files behind the skill links, and return the copy."""
    parent = state_dir / "agy-plugin"
    parent.mkdir(parents=True, exist_ok=True)
    parent.chmod(0o700)
    dest = parent / NAME
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(SOURCE, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    manifest = dest / _MANIFEST
    body = json.loads(manifest.read_text())
    body["version"] = plugin_version
    manifest.write_text(json.dumps(body, indent=2) + "\n")
    if cli:
        (dest / CLI_PATH).write_text(cli + "\n")
    return dest


def install(agy: str, path: Path) -> None:
    """Run `agy plugin install`. Raises OSError if it fails."""
    try:
        done = subprocess.run(
            [agy, "plugin", "install", str(path)],
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"agy plugin install: {exc}") from None
    if done.returncode != 0:
        out = (done.stderr or done.stdout).strip()
        raise OSError(f"agy plugin install: {out or done.returncode}")


def ensure(agy: str, state_dir: Path, client: str, force: bool = False) -> str:
    """Install the plugin if it is absent or has another version. With no
    `force`, keep a plugin that the user disabled. Return what was done.
    Raises OSError if agy fails."""
    want = version(client)
    found = installed(agy)
    if found is not None and not found.enabled and not force:
        return "disabled by the user; not updated"
    if found is not None and found.version == want and not force:
        return f"{want} is installed"
    install(agy, stage(state_dir, want, cli_path()))
    return f"installed {want}"


def check(agy: str, plugin_dir: Path | None, client: str | None) -> bool:
    """Install or update the plugin in `plugin_dir` for client version
    `client`, if neither is None. Return True if the plugin is installed and
    enabled."""
    if plugin_dir is not None and client is not None:
        done = ensure(agy, plugin_dir, client)
        if done.startswith("installed "):
            log.info("agy: plugin: %s", done)
    found = installed(agy)
    return found is not None and found.enabled
