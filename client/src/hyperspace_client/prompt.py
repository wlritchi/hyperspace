"""The first message of a session and its destination. Only this client
keeps the drafts. A draft has no session, lease or project event."""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from hyperspace_client import registry
from hyperspace_client.reach import workspace_ok
from hyperspace_client.state import State
from hyperspace_client.typeahead import Choice, directories, fuzzy, is_path
from hyperspace_protocol import ROOT, LaunchRequest, validate_launch_request


@dataclass
class Draft:
    host: str
    harness: str
    workspace: str
    project: str = ROOT
    model: str = ""
    text: str = ""
    cursor: int = 0
    key: str = field(default_factory=lambda: uuid.uuid4().hex)
    updated: float = 0
    # Only a default can change with the host.
    explicit_harness: bool = False

    def request(self) -> LaunchRequest:
        return validate_launch_request(
            {
                "host": self.host,
                "workspace": self.workspace,
                "prompt": self.text,
                "model": self.model or None,
            }
        )


@dataclass
class Drafts:
    state: State
    identity: str

    @property
    def prefix(self) -> str:
        return f"attach_draft:{self.identity}:"

    def save(self, draft: Draft) -> None:
        if draft.text.strip():
            draft.updated = time.time()
            self.state.put(self.prefix + draft.key, json.dumps(asdict(draft)))

    def remove(self, draft: Draft) -> None:
        self.state.delete(self.prefix + draft.key)

    def recent(self) -> list[Draft]:
        found: list[Draft] = []
        for key, value in self.state.items(self.prefix):
            try:
                draft = Draft(**json.loads(value))
            except (ValueError, TypeError):
                continue
            if key == self.prefix + draft.key:
                found.append(draft)
        return sorted(found, key=lambda d: d.updated, reverse=True)


@dataclass(frozen=True)
class Option:
    kind: Literal["host", "harness", "model", "workspace", "project"]
    name: str
    value: str
    detail: str = ""
    harness: str = ""


@dataclass
class Destinations:
    local: str
    cwd: str
    hosts: Mapping[str, Sequence[str]]
    homes: Mapping[str, str]
    workspaces: Callable[[str], Sequence[str]]
    projects: Sequence[Choice]
    last: str | None

    def default_harness(self, host: str) -> str:
        can = self.hosts.get(host, ())
        return self.last if self.last and self.last in can else can[0] if can else ""

    def options(self, draft: Draft, query: str) -> list[Option]:
        """Match a single @ word. Keep equal names with different meanings.
        The full path always shows, even when the basename matches."""
        choices: list[Option] = []
        host = draft.host
        home = self.homes.get(host)
        if is_path(query):
            paths = [query]
            if host == self.local and "\0" not in query:
                matches = directories(query)
                if matches and not os.path.isdir(os.path.expanduser(query)):
                    paths = matches
                else:
                    paths.extend(matches)
            for name in dict.fromkeys(paths):
                path = name
                if home and (name == "~" or name.startswith("~/")):
                    path = home.rstrip("/") + name[1:] or "/"
                choices.append(Option("workspace", name, path, path))
            return choices

        # Show the available harnesses and hosts before the longer model lists.
        available = {name for names in self.hosts.values() for name in names}
        harnesses = [h for h in registry.harnesses() if h.name in available]
        for h in harnesses:
            choices.append(Option("harness", h.name, h.name, h.display_name))
        for name in self.hosts:
            choices.append(
                Option("host", name, name, "this host" if name == self.local else "")
            )
        for h in harnesses:
            for alias in h.prompt_aliases:
                choices.append(Option("harness", alias, h.name, h.display_name))
            for alias, model in h.models.items():
                choices.append(
                    Option("model", alias, model, f"{h.name} · {model}", h.name)
                )
        paths = list(self.workspaces(host)) if host in self.hosts else []
        if (
            home
            and host == self.local
            and query
            and "/" not in query
            and "\0" not in query
        ):
            candidate = os.path.join(home, query)
            if os.path.isdir(candidate):
                paths.insert(0, candidate)
        for path in dict.fromkeys(paths):
            choices.append(Option("workspace", Path(path).name or "/", path, path))
        for p in self.projects:
            choices.append(Option("project", p.value[:8], p.value, p.label or p.note))
        ranked: list[tuple[bool, int, Option]] = []
        for option in choices:
            m = fuzzy(query, option.name) or fuzzy(query, option.detail)
            if m:
                ranked.append((query != option.name, -m[0], option))
        return [opt for _, _, opt in sorted(ranked, key=lambda row: row[:2])]

    def select(self, draft: Draft, option: Option) -> None:
        value = option.value
        if option.kind == "host":
            if draft.host != value:
                draft.host = value
                draft.workspace = self.cwd if value == self.local else ""
                if (
                    not draft.explicit_harness
                    and draft.harness not in self.hosts[value]
                ):
                    draft.harness = self.default_harness(value)
        elif option.kind == "harness":
            draft.harness, draft.model = value, ""
            draft.explicit_harness = True
        elif option.kind == "model":
            draft.harness, draft.model = option.harness, value
            draft.explicit_harness = True
        elif option.kind == "workspace":
            self.check_path(draft.host, value)
            draft.workspace = value
        else:
            draft.project = value

    def check_path(self, host: str, path: str) -> None:
        if not workspace_ok(path):
            raise ValueError(f"Choose a directory on {host} with @/path or @~/path")
        if host == self.local and not os.path.isdir(path):
            raise ValueError(f"No directory {path} on {host}")

    def check(self, draft: Draft) -> None:
        """Check a saved destination again. Never substitute a different host
        or harness when a draft can no longer run."""
        if draft.host not in self.hosts:
            raise ValueError(
                f"Choose a reachable host with @ ({draft.host} unavailable)"
            )
        if draft.harness not in self.hosts[draft.host]:
            raise ValueError(f"{draft.host} cannot start {draft.harness} sessions")
        self.check_path(draft.host, draft.workspace)
        if draft.text.strip():
            draft.request()
        elif draft.model:
            raise ValueError("Write a message for the selected model")
