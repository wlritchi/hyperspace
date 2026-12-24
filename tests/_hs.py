# vim: filetype=python
"""Test helpers: an in-process server, API clients, a fake Claude Code
config directory, and a fake keyring and token cache."""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError
from starlette.testclient import TestClient

from accounts import (
    Account,
    Accounts,
    AccountSources,
    Credential,
    dump_accounts,
    new_token,
)
from app import Settings, create_app
from hyperspace_client.api import Api
from hyperspace_client.builtin.claude_code.adapter import ClaudeCode, sanitize_path
from hyperspace_client.state import State
from hyperspace_client.sync import Context
from metrics import Metrics
from store import Store


@dataclass
class Server:
    store: Store
    app: Any
    tokens: dict[str, str] = field(default_factory=dict[str, str])
    clients: list[TestClient] = field(default_factory=list[TestClient])
    metrics: Metrics = field(default_factory=Metrics)

    def api(self, who: str) -> Api:
        client = TestClient(
            self.app,
            base_url="http://testserver/v1",
            headers={"Authorization": f"Bearer {self.tokens[who]}"},
        )
        self.clients.append(client)
        return Api("http://testserver", self.tokens[who], client=client)  # type: ignore[arg-type]

    def close(self) -> None:
        for c in self.clients:
            c.close()
        self.store.close()


def make_server(
    data: Path,
    hosts: dict[str, tuple[str, set[str], str]] | None = None,
    **settings: Any,
) -> Server:
    """`hosts` maps a name to (host, scopes, read scope). `settings` go to the
    server's `Settings`."""
    hosts = hosts or {
        "laptop": ("laptop", {"append", "read", "grant"}, "all"),
        "agent": ("agent-1", {"append", "read", "grant"}, "granted"),
    }
    data.mkdir(parents=True, exist_ok=True)
    tokens: dict[str, str] = {}
    creds: list[Credential] = []
    for name, (host, scopes, read) in hosts.items():
        token, cid, digest = new_token()
        tokens[name] = token
        creds.append(
            Credential(
                id=cid,
                secret_sha256=digest,
                host=host,
                scopes=frozenset(scopes),
                read=read,
            )
        )
    path = data / "accounts.toml"
    path.write_text(
        dump_accounts(
            Accounts({"default": Account(id="default", credentials=tuple(creds))})
        )
    )
    config = Settings(**{"data_dir": data, "requests_per_minute": 100_000, **settings})
    metrics = Metrics()
    store = Store(
        data,
        read_connections=config.read_connections,
        read_cache_bytes=config.read_cache_bytes,
        on_writer_hold=metrics.writer_hold_seconds.observe,
    )
    app = create_app(store, AccountSources(path), config, metrics)
    return Server(store, app, tokens, metrics=metrics)


def trust_all(path: Path) -> None:
    """Write a `.claude.json` at `path` that trusts each workspace: Claude
    Code trusts a directory below a trusted one (T-1 in the workspace trust
    spec)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"projects": {"/": {"hasTrustDialogAccepted": True}}}
    path.write_text(json.dumps(body))


class FakeClaude:
    """A Claude Code config directory with one project per workspace. Its
    `.claude.json` trusts each workspace."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        if not (root / ".claude.json").exists():
            trust_all(root / ".claude.json")
        self.adapter = ClaudeCode(root)

    def transcript(self, workspace: str, sid: str | None = None) -> Path:
        sid = sid or str(uuid.uuid4())
        project = self.root / "projects" / sanitize_path(workspace)
        project.mkdir(parents=True, exist_ok=True)
        path = project / f"{sid}.jsonl"
        path.touch()
        return path

    @staticmethod
    def write(path: Path, *records: dict[str, Any], partial: str = "") -> None:
        with open(path, "a") as f:
            f.writelines(json.dumps(r) + "\n" for r in records)
            f.write(partial)


def prompt(text: str, cwd: str = "/home/wlritchi/hyperspace") -> dict[str, Any]:
    return {
        "type": "user",
        "message": {"role": "user", "content": text},
        "cwd": cwd,
        "timestamp": "2026-10-13T10:00:00Z",
        "version": "2.1.288",
    }


def tool_call(name: str = "Bash") -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "toolu_1", "name": name, "input": {}}
            ],
        },
        "timestamp": "2026-10-13T10:00:01Z",
    }


def text_reply(text: str = "ok") -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
        "timestamp": "2026-10-13T10:00:02Z",
    }


def tool_result() -> dict[str, Any]:
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "x"}
            ],
        },
        "toolUseResult": {"stdout": "x"},
    }


def context(api: Api, state_dir: Path, fake: FakeClaude, host: str) -> Context:
    return Context(api=api, state=State(state_dir), adapter=fake.adapter, host=host)


class MemoryKeyring(KeyringBackend):
    """A keyring in memory. `fail` makes reads raise (a dismissed prompt);
    `gate` makes reads wait (a prompt that the user has not answered)."""

    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        super().__init__()
        self.items: dict[tuple[str, str], str] = {}
        self.reads = 0
        self.fail: Exception | None = None
        self.gate: threading.Event | None = None

    def get_password(self, service: str, username: str) -> str | None:
        self.reads += 1
        if self.gate is not None:
            self.gate.wait(10)
        if self.fail is not None:
            raise self.fail
        return self.items.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.items[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if self.items.pop((service, username), None) is None:
            raise PasswordDeleteError("no such password")


class MemoryCache:
    """The token cache in memory."""

    def __init__(self) -> None:
        self.items: dict[str, str] = {}

    def get(self, name: str, ttl: int) -> str | None:
        return self.items.get(name)

    def put(self, name: str, value: str, ttl: int) -> None:
        self.items[name] = value

    def delete(self, name: str) -> bool:
        return self.items.pop(name, None) is not None
