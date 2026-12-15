# vim: filetype=python
"""Rollouts and index rows of Codex 0.177.4 for the tests of the Codex
plugin. The records have the form and the keys of real rollouts (X-1 to X-5
in the harness plugins spec), with short texts and no private data."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import zstandard

ROOT = "019b2a10-0000-7000-8000-000000000001"
CHILD = "019b2a10-0000-7000-8000-000000000002"
FORK = "019b2a10-0000-7000-8000-000000000003"
WS = "/home/u/project"
STAMP = "2026-12-14T10:00:00.000Z"


def line(kind: str, payload: dict[str, Any], stamp: str = STAMP) -> bytes:
    return (
        json.dumps({"timestamp": stamp, "type": kind, "payload": payload}).encode()
        + b"\n"
    )


def meta(thread: str, cwd: str = WS, **extra: Any) -> bytes:
    body: dict[str, Any] = {
        "session_id": thread,
        "id": thread,
        "timestamp": STAMP,
        "cwd": cwd,
        "originator": "codex-tui",
        "cli_version": "0.177.4",
        "source": "cli",
        "thread_source": "user",
        "model_provider": "openai",
        "base_instructions": None,
        "history_mode": "paginated",
        **extra,
    }
    return line("session_meta", body)


def child_meta(thread: str, parent: str) -> bytes:
    spawn = {"parent_thread_id": parent, "depth": 1, "agent_role": "explorer"}
    return meta(
        thread,
        session_id=parent,
        parent_thread_id=parent,
        source={"subagent": {"thread_spawn": spawn}},
    )


def fork_meta(thread: str, source: str) -> bytes:
    base = {"thread_id": source, "end_ordinal_exclusive": 7, "end_byte_offset": 1234}
    return meta(thread, forked_from_id=source, history_base=base)


def turn(prompt: str, reply: str, model: str = "gpt-5.5") -> bytes:
    """One turn: the context, the prompt and the reply as items, and the
    events of the turn."""
    user = {
        "type": "UserMessage",
        "id": "u",
        "content": [{"type": "text", "text": prompt}],
    }
    agent = {
        "type": "AgentMessage",
        "id": "a",
        "phase": "final_answer",
        "content": [{"type": "Text", "text": reply}],
    }
    return b"".join(
        [
            line("event_msg", {"type": "task_started", "turn_id": "t"}),
            line("turn_context", {"turn_id": "t", "cwd": WS, "model": model}),
            line(
                "response_item",
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": prompt}],
                },
            ),
            line("event_msg", {"type": "item_completed", "turn_id": "t", "item": user}),
            line(
                "response_item",
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": reply}],
                },
            ),
            line(
                "event_msg", {"type": "item_completed", "turn_id": "t", "item": agent}
            ),
            line(
                "event_msg",
                {"type": "task_complete", "turn_id": "t", "last_agent_message": reply},
            ),
        ]
    )


def name(thread: str, time: str = "2026-12-14T10-00-00", rollout: str = "") -> str:
    tail = f"_{rollout}" if rollout else ""
    return f"rollout-{time}-{thread}{tail}.jsonl"


def write(home: Path, file_name: str, data: bytes, compressed: bool = False) -> Path:
    """Write a rollout to the sessions directory of its date."""
    day = file_name[8:18].replace("-", "/")
    path = home / "sessions" / day / file_name
    path.parent.mkdir(parents=True, exist_ok=True)
    if compressed:
        path = path.with_name(path.name + ".zst")
        path.write_bytes(zstandard.ZstdCompressor().compress(data))
    else:
        path.write_bytes(data)
    return path


def _threads_table(home: Path) -> sqlite3.Connection:
    home.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(home / "state_5.sqlite", timeout=5)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(
        "CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT,"
        " created_at INTEGER, updated_at INTEGER, source TEXT, cwd TEXT,"
        " title TEXT, archived INTEGER DEFAULT 0, archived_at INTEGER, name TEXT)"
    )
    return db


def index(
    home: Path,
    rows: list[tuple[str, str, str | None, str | None]],
    archived: bool = False,
) -> None:
    """Write `state_5.sqlite` with the threads table of Codex 0.177.4 (the
    columns that the plugin reads, and some others), in WAL mode."""
    db = _threads_table(home)
    for tid, path, title, thread_name in rows:
        db.execute(
            "INSERT OR REPLACE INTO threads (id, rollout_path, title, name, cwd,"
            " archived, archived_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tid, path, title, thread_name, WS, int(archived), 1 if archived else None),
        )
    db.commit()
    db.close()


def index_rows(home: Path) -> dict[str, tuple[str, int]]:
    """The rollout path and the archive flag of each row, by thread id."""
    if not (home / "state_5.sqlite").exists():
        return {}
    db = _threads_table(home)
    try:
        found = db.execute("SELECT id, rollout_path, archived FROM threads")
        return {tid: (path, archived) for tid, path, archived in found}
    finally:
        db.close()


def payload(event: str, transcript: Path | None, **fields: Any) -> dict[str, Any]:
    """A hook payload of `event` (the schemas of `codex-rs/hooks`)."""
    body: dict[str, Any] = {
        "hook_event_name": event,
        "session_id": ROOT,
        "transcript_path": str(transcript) if transcript is not None else None,
        "cwd": WS,
        "model": "gpt-5.5",
        "permission_mode": "default",
    }
    if event != "SessionStart":
        body["turn_id"] = "t"
    body.update(fields)
    return body
