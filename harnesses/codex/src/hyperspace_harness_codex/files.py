"""The `files` part of the Codex plugin: the sessions (threads) of Codex
and their logs (rollouts). See "Files" in "The Codex plugin" of the harness
plugins spec."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, cast

from hyperspace_client.harness_api import (
    SURRENDERED,
    LocalFile,
    LocalSession,
    encode_segment,
)
from hyperspace_harness_codex import rollout
from hyperspace_harness_codex.index import Index
from hyperspace_protocol import MAX_STATUS_EXCERPT

NAME = "codex"
# The directories of the rollouts in `CODEX_HOME`.
SESSIONS = "sessions"
ARCHIVED = "archived_sessions"
# The directory of the logs in the session file paths.
LOGS = "rollouts"
# The longest title that the plugin sends.
_TITLE_MAX = 500
# `excerpt` reads at most this much from the end of a plain rollout, and
# `first_cwd` at most this much from its start.
_WINDOW = 256 * 1024


def default_home(environ: dict[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    home = env.get("CODEX_HOME")
    return Path(home) if home else Path.home() / ".codex"


class CodexFiles:
    """The adapter of Codex. Each thread is a session, and each rollout of
    the thread is a log."""

    harness = NAME

    def __init__(self, home: Path) -> None:
        self.home = home
        self.index = Index(home)

    # --- Discovery -------------------------------------------------------------

    def _roots(self) -> list[Path]:
        return [self.home / SESSIONS, self.home / ARCHIVED]

    def scan(self) -> dict[str, list[Path]]:
        """The rollouts of each thread, by thread id. If both the plain file
        and the compressed file of a rollout exist, only the plain file
        counts: Codex writes it after the compressed one (X-2)."""
        by_thread: dict[str, dict[str, Path]] = {}
        for root in self._roots():
            for directory, dirnames, filenames in os.walk(root):
                dirnames.sort()
                for name in filenames:
                    if SURRENDERED in name:
                        continue
                    parsed = rollout.parse_name(name)
                    if parsed is None:
                        continue
                    logs = by_thread.setdefault(parsed.thread, {})
                    plain = rollout.plain_name(name)
                    if plain in logs and not parsed.compressed:
                        logs[plain] = Path(directory) / name
                    else:
                        logs.setdefault(plain, Path(directory) / name)
        return {tid: sorted(logs.values()) for tid, logs in by_thread.items()}

    def local_main(self, thread: str, logs: list[Path]) -> Path:
        """The log that the index names for the thread, else the newest log
        in the order of Codex (X-30). After a revert, the thread has more
        than one log (X-3)."""
        row = self.index.get(thread)
        if row is not None and row.rollout_path:
            want = rollout.plain_name(Path(row.rollout_path).name)
            for path in logs:
                if rollout.plain_name(path.name) == want:
                    return path
        return max(logs, key=order)

    def discover(self) -> list[LocalSession]:
        return [
            LocalSession(NAME, tid, self.local_main(tid, logs))
            for tid, logs in sorted(self.scan().items())
        ]

    def _inside(self, path: Path) -> bool:
        return any(path.is_relative_to(root) for root in self._roots())

    def session_for_transcript(self, path: Path) -> LocalSession | None:
        parsed = rollout.parse_name(path.name)
        if parsed is None or not self._inside(Path(os.path.abspath(path))):
            return None
        logs = self.scan().get(parsed.thread)
        if not logs:
            return None
        return LocalSession(NAME, parsed.thread, self.local_main(parsed.thread, logs))

    def logs(self, thread: str) -> list[Path]:
        return self.scan().get(thread, [])

    def files(self, session: LocalSession, metadata: dict[str, Any]) -> list[LocalFile]:
        return [
            LocalFile(rel_path(path.name), "log", path)
            for path in self.logs(session.session_id) or [session.transcript]
        ]

    def read(self, file: LocalFile) -> bytes | None:
        if file.path.name.endswith(rollout.ZST):
            return rollout.read(file.path)
        return None

    # --- Records ---------------------------------------------------------------

    def commit_boundary(self, rel_path: str, data: bytes) -> int:
        return data.rfind(b"\n") + 1

    def activity(self, rel_path: str, data: bytes) -> int:
        return sum(1 for r in rollout.records(data) if rollout.is_activity(r))

    def update_metadata(
        self, metadata: dict[str, Any], rel_path: str, data: bytes
    ) -> dict[str, Any]:
        meta = dict(metadata)
        links: dict[str, str] = dict(meta.get("links") or {})
        for record in rollout.records(data):
            meta["record_count"] = int(meta.get("record_count", 0)) + 1
            stamp = record.get("timestamp")
            if isinstance(stamp, str):
                meta.setdefault("first_timestamp", stamp)
                meta["last_timestamp"] = stamp
            body = rollout.payload(record)
            kind = record.get("type")
            if kind in ("session_meta", "turn_context") and isinstance(
                body.get("cwd"), str
            ):
                meta["cwd"] = body["cwd"]
            moved = rollout.settings_cwd(record, meta.get("_thread"))
            if moved is not None:
                meta["cwd"] = moved
            if kind == "session_meta":
                if isinstance(body.get("id"), str):
                    meta.setdefault("_thread", body["id"])
                if isinstance(body.get("cli_version"), str):
                    meta["harness_version"] = body["cli_version"]
                parent = rollout.parent(body)
                if parent is not None:
                    links["parent"] = parent
                if isinstance(body.get("forked_from_id"), str):
                    links["forked_from"] = body["forked_from_id"]
            elif kind == "turn_context" and isinstance(body.get("model"), str):
                meta["model"] = body["model"]
            elif "title" not in meta:
                found = rollout.message(record)
                if found is not None and found.role == "user" and found.text:
                    meta["title"] = found.text[:_TITLE_MAX]
        if links:
            meta["links"] = links
        return meta

    def session_metadata(self, session: LocalSession) -> dict[str, Any]:
        """The title from the index: the name that the user set, else the
        first prompt (X-5). And `bases`: the other threads whose rollouts
        the rollouts of this thread point into (X-4, X-28), so that a host
        with no copy knows the dependencies before it downloads the files."""
        sid = session.session_id
        row = self.index.get(sid)
        title = row.display_title if row is not None else None
        out: dict[str, Any] = {"title": title[:_TITLE_MAX]} if title else {}
        bases = self.bases(sid)
        if bases:
            out["bases"] = bases
        return out

    def owners(self) -> dict[str, str]:
        """The thread of each local rollout, by rollout id."""
        return {
            parsed.rollout_id: parsed.thread
            for logs in self.scan().values()
            for path in logs
            if (parsed := rollout.parse_name(path.name)) is not None
        }

    def bases(self, thread: str) -> list[str]:
        """The other threads whose local rollouts the rollouts of `thread`
        point into. A base that is not on this host does not count."""
        owners: dict[str, str] | None = None
        found: set[str] = set()
        for path in self.logs(thread):
            meta = self.first_meta(path)
            base = rollout.history_base(meta) if meta is not None else None
            if base is None:
                continue
            if owners is None:
                owners = self.owners()
            owner = owners.get(base)
            if owner is not None and owner != thread:
                found.add(owner)
        return sorted(found)

    def first_meta(self, path: Path) -> dict[str, Any] | None:
        """The `session_meta` at the start of the rollout `path`."""
        return rollout.first_meta(_head(path))

    def first_cwd(self, session: LocalSession) -> str | None:
        meta = self.first_meta(session.transcript)
        cwd = meta.get("cwd") if meta is not None else None
        return cwd if isinstance(cwd, str) else None

    def is_stub(self, session: LocalSession) -> bool:
        """True for a log with no `response_item` yet, for example a thread
        that got no message. A log with a `history_base` is not a stub: its
        conversation is in its base (X-28, X-29)."""
        path = session.transcript
        meta = self.first_meta(path)
        if meta is not None and rollout.history_base(meta) is not None:
            return False
        try:
            if path.name.endswith(rollout.ZST):
                lines = rollout.read(path).splitlines()
                return not any(_is_response(line) for line in lines)
            with open(path, "rb") as f:
                return not any(_is_response(line) for line in f)
        except OSError:
            return False

    def sync_workspace(self, session_id: str, recorded: str | None) -> str | None:
        return None

    def depends_on(self, metadata: dict[str, Any]) -> list[str]:
        """The threads of `bases` (see `session_metadata`): Codex reads
        their rollouts to load this thread."""
        bases = metadata.get("bases")
        if not isinstance(bases, list):
            return []
        return [b for b in cast(list[Any], bases) if isinstance(b, str)]

    def excerpt(self, transcript: Path) -> str | None:
        text = rollout.last_reply(_tail(transcript))
        if text and len(text) > MAX_STATUS_EXCERPT:
            text = text[: MAX_STATUS_EXCERPT - 1] + "…"
        return text


def rel_path(name: str) -> str:
    """The session file path of the rollout with the file name `name`."""
    return f"{LOGS}/{encode_segment(rollout.plain_name(name))}"


def order(path: Path) -> tuple[str, str]:
    """The sort key of Codex for the rollouts of one thread (X-30)."""
    parsed = rollout.parse_name(path.name)
    return parsed.order if parsed is not None else ("", "")


def _is_response(line: bytes) -> bool:
    if b'"response_item"' not in line:
        return False
    found = rollout.records(line)
    return bool(found) and found[0].get("type") == "response_item"


def _head(path: Path) -> bytes:
    """The first line of a rollout, or its first `_WINDOW` bytes."""
    try:
        if path.name.endswith(rollout.ZST):
            return rollout.read(path).split(b"\n", 1)[0]
        with open(path, "rb") as f:
            return f.readline(_WINDOW)
    except OSError:
        return b""


def _tail(path: Path) -> bytes:
    """The complete records in the last `_WINDOW` bytes of a rollout."""
    try:
        if path.name.endswith(rollout.ZST):
            return rollout.read(path)
        with open(path, "rb") as f:
            start = max(0, f.seek(0, os.SEEK_END) - _WINDOW)
            f.seek(start)
            data = f.read()
    except OSError:
        return b""
    return data[data.find(b"\n") + 1 :] if start else data
