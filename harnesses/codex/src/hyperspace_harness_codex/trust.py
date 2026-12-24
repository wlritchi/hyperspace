"""The trust of a workspace in Codex: `[projects."<path>"] trust_level` in
`config.toml` (T-4 of the workspace trust spec). Codex keys the trust of a
git repository by the root of its main checkout, and a linked worktree or a
subdirectory of that repository gets the same trust."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import tomlkit
from tomlkit.items import Table

from hyperspace_client.harness_api import main_checkout, replace_file

CONFIG = "config.toml"
TRUSTED = "trusted"


class CodexTrust:
    effects = "the settings and hooks in .codex/, and the guidance in AGENTS.md files"

    def __init__(self, home: Path, codex: str = "codex") -> None:
        self.path = home / CONFIG
        self.codex = codex

    def _text(self) -> str:
        try:
            return self.path.read_text()
        except FileNotFoundError:
            return ""

    def _levels(self) -> dict[str, object] | None:
        """The `trust_level` of each real path, or None if the file cannot
        be read."""
        try:
            doc = tomlkit.parse(self._text())
        except (OSError, ValueError):
            return None
        projects = doc.get("projects")
        if not isinstance(projects, Table):
            return {}
        found: dict[str, object] = {}
        for key, entry in projects.items():
            if isinstance(entry, Table) and "trust_level" in entry:
                found[os.path.realpath(str(key))] = entry["trust_level"]
        return found

    @staticmethod
    def _key(workspace: str) -> str:
        """The path that Codex itself writes for `workspace`."""
        return main_checkout(workspace) or os.path.realpath(workspace)

    def installed(self) -> bool:
        return shutil.which(self.codex) is not None or self.path.exists()

    def trusts(self, workspace: str) -> bool:
        levels = self._levels()
        if not levels:
            return False
        # An entry of the workspace itself wins, also one that is not
        # "trusted" (for example "untrusted" from a choice of the user).
        own = levels.get(os.path.realpath(workspace))
        if own is not None:
            return own == TRUSTED
        return levels.get(self._key(workspace)) == TRUSTED

    def ensure(self, workspace: str) -> bool:
        return self.trusts(workspace)

    def grant(self, workspace: str) -> bool:
        if self.trusts(workspace):
            return False
        try:
            doc = tomlkit.parse(self._text())
        except ValueError as exc:
            raise OSError(f"{self.path}: {exc}") from exc
        projects = doc.get("projects")
        if projects is None:
            projects = tomlkit.table(is_super_table=True)
            doc["projects"] = projects
        if not isinstance(projects, Table):
            raise OSError(f"{self.path}: projects is not a table")
        # An entry of the workspace itself that is not "trusted" would win
        # over the main checkout, so change that entry.
        real = os.path.realpath(workspace)
        key = real if real in (self._levels() or {}) else self._key(workspace)
        entry = next(
            (
                value
                for name, value in projects.items()
                if isinstance(value, Table) and os.path.realpath(str(name)) == key
            ),
            None,
        )
        if entry is None:
            entry = tomlkit.table()
            projects[key] = entry
        entry["trust_level"] = TRUSTED
        replace_file(self.path, tomlkit.dumps(doc))  # pyright: ignore[reportUnknownMemberType]
        return True
