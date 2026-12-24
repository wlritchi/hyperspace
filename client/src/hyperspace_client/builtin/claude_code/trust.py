"""The trust of a workspace in Claude Code: `hasTrustDialogAccepted` in the
`projects` of `.claude.json`. See "Claude Code" in "The trust part" of the
workspace trust spec, and T-1 and T-2 there."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, cast

from hyperspace_client.harness_api import (
    HarnessContext,
    linked_worktree_of,
    replace_file,
)

KEY = "hasTrustDialogAccepted"


def config_file(env: dict[str, str] | None = None) -> Path:
    """The global configuration of Claude Code, which holds the trust."""
    value = (os.environ if env is None else env).get("CLAUDE_CONFIG_DIR")
    if value:
        return Path(value) / ".claude.json"
    return Path.home() / ".claude.json"


class ClaudeTrust:
    effects = (
        "hooks, MCP servers, settings, skills and agents in .claude/ and "
        ".mcp.json, and the guidance in CLAUDE.md files"
    )

    def __init__(self, claude: str = "claude", path: Path | None = None) -> None:
        self.claude = claude
        self.path = path or config_file()

    def _read(self) -> dict[str, Any] | None:
        """The configuration, {} if the file does not exist, or None if it
        is not a JSON object."""
        try:
            body: object = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            return None
        return cast(dict[str, Any], body) if isinstance(body, dict) else None

    def _trusted(self, body: dict[str, Any], workspace: str) -> bool:
        """True if `workspace` or a parent has the key (T-1)."""
        projects = body.get("projects")
        if not isinstance(projects, dict):
            return False
        projects = cast(dict[str, object], projects)
        here = Path(os.path.realpath(workspace))
        for path in (here, *here.parents):
            entry = projects.get(str(path))
            if (
                isinstance(entry, dict)
                and cast(dict[str, object], entry).get(KEY) is True
            ):
                return True
        return False

    def installed(self) -> bool:
        return shutil.which(self.claude) is not None or self.path.exists()

    def trusts(self, workspace: str) -> bool:
        body = self._read()
        if body is None:
            return False
        if self._trusted(body, workspace):
            return True
        main = linked_worktree_of(workspace)
        return main is not None and self._trusted(body, main)

    def ensure(self, workspace: str) -> bool:
        body = self._read()
        if body is None:
            return False
        if self._trusted(body, workspace):
            return True
        main = linked_worktree_of(workspace)
        if main is None or not self._trusted(body, main):
            return False
        try:
            self.grant(workspace)
        except OSError:
            return False
        return True

    def grant(self, workspace: str) -> bool:
        body = self._read()
        if body is None:
            raise OSError(f"{self.path} is not a JSON object")
        if self._trusted(body, workspace):
            return False
        projects = body.setdefault("projects", {})
        if not isinstance(projects, dict):
            raise OSError(f"projects in {self.path} is not a JSON object")
        projects = cast(dict[str, Any], projects)
        key = os.path.realpath(workspace)
        entry = projects.get(key)
        if not isinstance(entry, dict):
            entry = {}
            projects[key] = entry
        cast(dict[str, Any], entry)[KEY] = True
        replace_file(self.path, json.dumps(body, indent=2) + "\n")
        return True


def make(hctx: HarnessContext) -> ClaudeTrust:
    return ClaudeTrust(hctx.settings["bin"])
