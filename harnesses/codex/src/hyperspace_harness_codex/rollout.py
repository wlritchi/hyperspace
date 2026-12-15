"""The rollout files of Codex: their names and their records. See "Facts
about Codex" (X-1 to X-4) in the harness plugins spec.

A rollout is JSON Lines. Each record is `{timestamp, type, payload}`. The
first record is `session_meta`. A paginated rollout keeps the messages in
`event_msg` records of the type `item_completed`; an older one in
`event_msg` records of the types `user_message` and `agent_message`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import zstandard

# The suffix of a rollout that Codex compressed (X-2).
ZST = ".zst"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# `rollout-<local time>-<thread id>[_<rollout id>].jsonl[.zst]`. A revert
# adds the rollout id (X-3).
_NAME = re.compile(
    r"rollout-(?P<stamp>(?P<date>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"T\d{2}-\d{2}-\d{2})"
    rf"-(?P<thread>{_UUID})(?:_(?P<rollout>[0-9A-Za-z-]{{1,64}}))?\.jsonl"
    rf"(?P<zst>{re.escape(ZST)})?"
)
# The record types that are activity.
_ACTIVITY = frozenset({"response_item", "event_msg"})


@dataclass(frozen=True)
class Name:
    """The parts of the file name of a rollout."""

    thread: str
    # The rollout id of a log after a revert, else None.
    rollout: str | None
    compressed: bool
    # The directory of the date, `YYYY/MM/DD`.
    day: str
    # The local time of the start of the rollout, `YYYY-MM-DDThh-mm-ss`.
    stamp: str

    @property
    def rollout_id(self) -> str:
        """The id that a `history_base` names (X-28): the rollout id after a
        revert, else the thread id."""
        return self.rollout or self.thread

    @property
    def order(self) -> tuple[str, str]:
        """The sort key of Codex for the rollouts of one thread: the newest
        is the last (X-30)."""
        return (self.stamp, self.rollout_id)

    def renamed(self, thread: str, rollout: str | None) -> str:
        """The plain file name of this rollout with other ids."""
        suffix = f"_{rollout}" if rollout else ""
        return f"rollout-{self.stamp}-{thread}{suffix}.jsonl"


def parse_name(name: str) -> Name | None:
    found = _NAME.fullmatch(name)
    if found is None:
        return None
    return Name(
        found["thread"],
        found["rollout"],
        found["zst"] is not None,
        f"{found['date']}/{found['month']}/{found['day']}",
        found["stamp"],
    )


def plain_name(name: str) -> str:
    """The name of the plain file of a rollout: without `.zst`."""
    return name.removesuffix(ZST)


def read(path: Path) -> bytes:
    """The bytes of a rollout: the bytes of the plain file, also for a
    compressed one."""
    if path.name.endswith(ZST):
        with open(path, "rb") as f:
            return zstandard.ZstdDecompressor().stream_reader(f).read()
    return path.read_bytes()


def records(data: bytes) -> list[dict[str, Any]]:
    """The complete records of `data`. A line that is not a JSON object is
    skipped."""
    out: list[dict[str, Any]] = []
    for line in data.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(cast(dict[str, Any], value))
    return out


def payload(record: dict[str, Any]) -> dict[str, Any]:
    value = record.get("payload")
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def first_meta(data: bytes) -> dict[str, Any] | None:
    """The payload of the `session_meta` record at the start of `data`."""
    line = data.split(b"\n", 1)[0]
    found = records(line)
    if not found or found[0].get("type") != "session_meta":
        return None
    return payload(found[0])


def is_activity(record: dict[str, Any]) -> bool:
    return record.get("type") in _ACTIVITY


def parent(meta: dict[str, Any]) -> str | None:
    """The parent thread of a subagent's thread."""
    found = _text(meta.get("parent_thread_id"))
    if found is not None:
        return found
    source = meta.get("source")
    if isinstance(source, dict):
        spawn = cast(dict[str, Any], source).get("subagent")
        if isinstance(spawn, dict):
            inner = cast(dict[str, Any], spawn).get("thread_spawn")
            if isinstance(inner, dict):
                return _text(cast(dict[str, Any], inner).get("parent_thread_id"))
    return None


def history_base(meta: dict[str, Any]) -> str | None:
    """The rollout id of the rollout whose records a paginated fork or a
    revert points into (X-4, X-28)."""
    base = meta.get("history_base")
    if isinstance(base, dict):
        return _text(cast(dict[str, Any], base).get("thread_id"))
    return None


def settings_cwd(record: dict[str, Any], thread: object) -> str | None:
    """The directory of a `thread_settings_applied` event of `thread`, which
    a resume with a different directory writes (X-31). Codex ignores such an
    event of a different thread, which a copy of a rollout can hold."""
    if record.get("type") != "event_msg":
        return None
    body = payload(record)
    if body.get("type") != "thread_settings_applied" or body.get("thread_id") != thread:
        return None
    settings = body.get("thread_settings")
    if not isinstance(settings, dict):
        return None
    return _text(cast(dict[str, Any], settings).get("cwd"))


def _message_text(content: object) -> str:
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in cast(list[Any], content):
        if isinstance(item, dict):
            text = cast(dict[str, Any], item).get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


@dataclass(frozen=True)
class Message:
    role: str  # "user" or "agent"
    text: str


def message(record: dict[str, Any]) -> Message | None:
    """The message of the user or of the agent that `record` holds, else
    None. Only the `event_msg` records count, so that each message counts
    once."""
    if record.get("type") != "event_msg":
        return None
    body = payload(record)
    kind = body.get("type")
    if kind == "item_completed":
        item = body.get("item")
        if not isinstance(item, dict):
            return None
        item = cast(dict[str, Any], item)
        text = _message_text(item.get("content"))
        if item.get("type") == "UserMessage":
            return Message("user", text)
        if item.get("type") == "AgentMessage":
            return Message("agent", text)
        return None
    if kind == "user_message" and isinstance(body.get("message"), str):
        return Message("user", body["message"])
    if kind == "agent_message" and isinstance(body.get("message"), str):
        return Message("agent", body["message"])
    return None


def messages(data: bytes) -> list[Message]:
    return [m for r in records(data) if (m := message(r)) is not None]


def first_prompt(data: bytes) -> str | None:
    for m in messages(data):
        if m.role == "user" and m.text:
            return m.text
    return None


def last_reply(data: bytes) -> str | None:
    """The last message of the agent after the last prompt."""
    found: str | None = None
    for m in messages(data):
        if m.role == "user":
            found = None
        elif m.text:
            found = m.text
    return found
