"""The trust of a workspace in agy: `trustedWorkspaces` in
`<data>/settings.json` (G-7). See "agy" in "The trust part" of the
workspace trust spec."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, cast

from hyperspace_client.harness_api import linked_worktree_of, replace_file

KEY = "trustedWorkspaces"


class AgyTrust:
    effects = (
        "rules, workflows and skills in .agents/, and the guidance in "
        "AGENTS.md and GEMINI.md files"
    )

    def __init__(self, data_dir: Path, agy: str = "agy") -> None:
        self.path = data_dir / "settings.json"
        self.agy = agy

    def _read(self) -> dict[str, Any] | None:
        """The settings, {} if the file does not exist, or None if it is not
        a JSON object."""
        try:
            body: object = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            return None
        return cast(dict[str, Any], body) if isinstance(body, dict) else None

    @staticmethod
    def _listed(body: dict[str, Any], workspace: str) -> bool:
        """True if `workspace` is in the list. agy 1.5.22 compares the exact
        path: a directory in a trusted directory is not trusted."""
        trusted = body.get(KEY)
        if not isinstance(trusted, list):
            return False
        want = os.path.realpath(workspace)
        return any(
            isinstance(t, str) and os.path.realpath(t) == want
            for t in cast(list[object], trusted)
        )

    def installed(self) -> bool:
        return shutil.which(self.agy) is not None or self.path.exists()

    def trusts(self, workspace: str) -> bool:
        body = self._read()
        if body is None:
            return False
        if self._listed(body, workspace):
            return True
        main = linked_worktree_of(workspace)
        return main is not None and self._listed(body, main)

    def ensure(self, workspace: str) -> bool:
        # agy compares the exact path, so a worktree needs its own entry, or
        # agy shows its prompt there.
        if not self.trusts(workspace):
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
        if self._listed(body, workspace):
            return False
        trusted = body.setdefault(KEY, [])
        if not isinstance(trusted, list):
            raise OSError(f"{KEY} in {self.path} is not a list")
        cast(list[object], trusted).append(os.path.realpath(workspace))
        replace_file(self.path, json.dumps(body, indent=2) + "\n")
        return True
