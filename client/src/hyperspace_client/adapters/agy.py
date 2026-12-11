"""The adapter of the `agy` flavor: the files of the Antigravity CLI.

See "The agy adapter" in the agy sessions spec. The session id is the
conversation id. The adapter backs up one log of each conversation,
`transcript_full.jsonl`, which agy writes one step at a time and extends at
its end (G-2 in the spec).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from hyperspace_client.adapters import LocalFile, LocalSession
from hyperspace_protocol import MAX_STATUS_EXCERPT

HARNESS = "agy"
FLAVOR = "agy"
LOG = "transcript_full.jsonl"
# agy sets this in the environment of the agent's shells (G-6). It is also
# the agy option of the data directory.
DATA_ENV = "ANTIGRAVITY_APP_DATA_DIR"
SESSION_ENV = "ANTIGRAVITY_CONVERSATION_ID"
# The path of the log in the directory `brain/<id>/` (G-1).
_LOG_PARTS = (".system_generated", "logs", LOG)
# agy conversation ids are UUIDs.
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_METADATA = Path("cache") / "conversation_metadata.json"
# agy's index of its conversations: the title, the workspaces, and the
# parent of a subagent's conversation. agy writes it in WAL mode, so a
# reader must see the WAL too.
_SUMMARIES = "conversation_summaries.db"
_VERSION_TIMEOUT = 10.0
# The step types whose `content` `format_tail` shows.
_PROMPT = "USER_INPUT"
_RESPONSE = "PLANNER_RESPONSE"
# agy puts the text of the user in this element of a USER_INPUT step, with
# other elements (for example the local time) after it.
_REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.DOTALL)
# The `source` of a step that the user typed (P-8 in the agy plugin spec).
_USER_SOURCE = "USER_EXPLICIT"
# The tool that shows a question to the user (P-9).
ASK_TOOL = "ask_question"
# The excerpt and the check of a turn start read only the end of the log.
_TAIL_WINDOW = 256 * 1024


def default_data_dir() -> Path:
    value = os.environ.get(DATA_ENV)
    return Path(value) if value else Path.home() / ".gemini" / "antigravity-cli"


def _steps(data: bytes) -> list[dict[str, Any]]:
    """The complete step records in `data`. `data` can start or end in the
    middle of a record; such a part does not parse and is skipped."""
    out: list[dict[str, Any]] = []
    for line in data.split(b"\n"):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)  # pyright: ignore[reportUnknownArgumentType]
    return out


def _tail_steps(path: Path) -> list[dict[str, Any]]:
    """The complete steps in the end of the log at `path`."""
    try:
        with open(path, "rb") as f:
            start = max(0, f.seek(0, os.SEEK_END) - _TAIL_WINDOW)
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    if start:
        data = data[data.find(b"\n") + 1 :]
    return _steps(data)


def process_start(pid: int) -> str:
    """The start time of a process (field 22 of /proc/<pid>/stat), so that
    a reused pid is not the same process. "" if it cannot be read, for
    example off Linux."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat[stat.rfind(")") + 2 :].split()[19]
    except (OSError, IndexError):
        return ""


def _uri_path(uri: object) -> str | None:
    """The absolute path of a `file://` URI, or None."""
    if not isinstance(uri, str):
        return None
    parsed = urlparse(uri)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    path = unquote(parsed.path)
    return path if path.startswith("/") and "\x00" not in path else None


@dataclass(frozen=True)
class Summary:
    """A row of `conversation_summaries.db`."""

    title: str
    workspaces: list[str]
    # The conversation of the agent that started this subagent, or "".
    parent: str


def _uris(value: object) -> list[str]:
    """The paths of the `file://` URIs in a JSON list, in their order."""
    try:
        found = json.loads(value) if isinstance(value, str) and value else []
    except ValueError:
        return []
    if not isinstance(found, list):
        return []
    paths = [_uri_path(uri) for uri in found]  # pyright: ignore[reportUnknownVariableType]
    return [path for path in paths if path is not None]


def _prompt_text(step: dict[str, Any]) -> str:
    content = step.get("content")
    if not isinstance(content, str):
        return ""
    found = _REQUEST.search(content)
    return found.group(1) if found else content


class Agy:
    """The files of agy in one data directory (`<data>` in the spec)."""

    harness = HARNESS
    flavor = FLAVOR

    def __init__(self, data_dir: Path | None = None, agy: str = "agy") -> None:
        self.data_dir = data_dir or default_data_dir()
        self.agy = agy
        self._version: str | None = None
        self._version_read = False
        self._metadata: tuple[tuple[int, int], dict[str, Any]] | None = None
        self._summary_rows: tuple[tuple[int, ...], dict[str, Summary]] | None = None

    @property
    def config_dir(self) -> Path:
        """The data directory: the launcher lock and the heartbeat source."""
        return self.data_dir

    @property
    def presence_dir(self) -> Path:
        return self.data_dir / "presence"

    def log_path(self, session_id: str) -> Path:
        return self.data_dir.joinpath("brain", session_id, *_LOG_PARTS)

    def brain_dir(self, session_id: str) -> Path:
        return self.data_dir / "brain" / session_id

    # --- Discovery -----------------------------------------------------------

    def discover(self) -> list[LocalSession]:
        """The conversations with a log and a database. The conversation of
        a subagent is a child session if agy's index gives its parent, and
        is skipped if only the cache marks it internal."""
        brain = self.data_dir / "brain"
        if not brain.is_dir():
            return []
        out: list[LocalSession] = []
        for entry in sorted(brain.iterdir()):
            if not _ID.fullmatch(entry.name) or entry.is_symlink():
                continue
            path = self.log_path(entry.name)
            # `agy conversations clean` deletes the `.db`, but keeps the log.
            if (
                path.is_file()
                and self.has_conversation(entry.name)
                and (
                    self.parent(entry.name) is not None
                    or not self.is_internal(entry.name)
                )
            ):
                out.append(LocalSession(HARNESS, entry.name, path))
        return out

    def session_for_transcript(self, path: Path) -> LocalSession | None:
        parts = path.parts
        if len(parts) < 5 or parts[-3:] != _LOG_PARTS:
            return None
        sid = parts[-4]
        if not _ID.fullmatch(sid) or parts[-5] != "brain":
            return None
        return LocalSession(HARNESS, sid, path)

    def find_transcripts(self, session_id: str) -> list[Path]:
        path = self.log_path(session_id)
        return [path] if _ID.fullmatch(session_id) and path.is_file() else []

    # --- Conversation metadata (G-8) -------------------------------------------

    def _conversations(self) -> dict[str, Any]:
        path = self.data_dir / _METADATA
        try:
            st = path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
            if self._metadata is not None and self._metadata[0] == stamp:
                return self._metadata[1]
            body = json.loads(path.read_text())
        except (OSError, ValueError):
            return {}
        found = body.get("conversations") if isinstance(body, dict) else None
        conversations: dict[str, Any] = found if isinstance(found, dict) else {}  # pyright: ignore[reportUnknownVariableType]
        self._metadata = (stamp, conversations)
        return conversations

    def _summaries(self) -> dict[str, Summary]:
        """The rows of agy's index, read again when the database or its WAL
        changes. Empty if agy has no index or its schema is not known."""
        path = self.data_dir / _SUMMARIES
        stamp: list[int] = []
        for part in (path, path.with_name(_SUMMARIES + "-wal")):
            try:
                st = part.stat()
            except OSError:
                stamp += [0, 0]
                continue
            stamp += [st.st_mtime_ns, st.st_size]
        if stamp[:2] == [0, 0]:
            return {}
        if self._summary_rows is not None and self._summary_rows[0] == tuple(stamp):
            return self._summary_rows[1]
        rows: dict[str, Summary] = {}
        try:
            db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
            try:
                for sid, title, uris, parent in db.execute(
                    "SELECT conversation_id, title, workspace_uris,"
                    " parent_conversation_id FROM conversation_summaries"
                ):
                    if isinstance(sid, str):
                        rows[sid] = Summary(
                            title if isinstance(title, str) else "",
                            _uris(uris),
                            parent if isinstance(parent, str) else "",
                        )
            finally:
                db.close()
        except sqlite3.Error:
            return {}
        self._summary_rows = (tuple(stamp), rows)
        return rows

    def parent(self, session_id: str) -> str | None:
        """The conversation that started this subagent's conversation."""
        found = self._summaries().get(session_id)
        if found is None or not _ID.fullmatch(found.parent):
            return None
        return found.parent

    def _entry(self, session_id: str) -> dict[str, Any]:
        entry = self._conversations().get(session_id)
        return entry if isinstance(entry, dict) else {}  # pyright: ignore[reportUnknownVariableType]

    def _summary(self, session_id: str) -> dict[str, Any]:
        summary = self._entry(session_id).get("summary")
        return summary if isinstance(summary, dict) else {}  # pyright: ignore[reportUnknownVariableType]

    def is_internal(self, session_id: str) -> bool:
        """True for a conversation of a subagent. agy 1.5.22 sets
        `is_internal` in its metadata entry, and its summary is empty."""
        entry = self._entry(session_id)
        return (
            entry.get("is_internal") is True
            or self._summary(session_id).get("Internal") is True
        )

    def workspace(self, session_id: str) -> str | None:
        """The first `file://` URI of the conversation's workspaces, from
        agy's index, else from its cache."""
        found = self._summaries().get(session_id)
        if found is not None and found.workspaces:
            return found.workspaces[0]
        uris = self._summary(session_id).get("WorkspaceURIs")
        if not isinstance(uris, list):
            return None
        for uri in uris:  # pyright: ignore[reportUnknownVariableType]
            path = _uri_path(uri)
            if path is not None:
                return path
        return None

    def no_workspace(self, path: str) -> bool:
        """True if `path` is the placeholder of a session with no workspace:
        a directory in the data directory (see `sync_workspace`)."""
        return Path(path).is_relative_to(self.data_dir)

    def sync_workspace(self, session_id: str, recorded: str | None) -> str:
        """The workspace of a session for the server: the conversation's own
        workspace, else `recorded` (where the driver started agy), else the
        session's directory in the data directory. The server needs an
        absolute path. A resume does not use that directory."""
        found = self.workspace(session_id)
        if found:
            return found
        if recorded and os.path.isabs(recorded) and not self.no_workspace(recorded):
            return recorded
        return str(self.brain_dir(session_id))

    def has_conversation(self, session_id: str) -> bool:
        """True if agy can resume the conversation on this host (G-1)."""
        return (
            bool(_ID.fullmatch(session_id))
            and (self.data_dir / "conversations" / f"{session_id}.db").is_file()
        )

    def conversation_ids(self) -> set[str]:
        """The conversations that agy can resume on this host."""
        try:
            names = os.listdir(self.data_dir / "conversations")
        except OSError:
            return set()
        return {
            n.removesuffix(".db")
            for n in names
            if n.endswith(".db") and _ID.fullmatch(n.removesuffix(".db"))
        }

    def trusts(self, workspace: str) -> bool:
        """True if `workspace` is in `trustedWorkspaces` of agy's settings.
        agy 1.5.22 compares the exact path: a directory in a trusted
        directory is not trusted. With `-i`, agy runs the first turn while
        it shows the trust prompt (G-7), so a start with a prompt must check
        first."""
        try:
            body = json.loads((self.data_dir / "settings.json").read_text())
        except (OSError, ValueError):
            return False
        trusted = body.get("trustedWorkspaces") if isinstance(body, dict) else None
        if not isinstance(trusted, list):
            return False
        want = os.path.realpath(workspace)
        return any(
            isinstance(t, str) and os.path.realpath(t) == want
            for t in trusted  # pyright: ignore[reportUnknownVariableType]
        )

    def harness_version(self) -> str | None:
        """The output of `agy --version`, read once."""
        if not self._version_read:
            self._version_read = True
            try:
                done = subprocess.run(
                    [self.agy, "--version"],
                    check=False,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=_VERSION_TIMEOUT,
                )
            except (OSError, subprocess.TimeoutExpired):
                return None
            line = done.stdout.strip().splitlines()[-1:] if done.returncode == 0 else []
            self._version = line[0][:100] if line else None
        return self._version

    # --- Files and content -------------------------------------------------------

    def files(self, session: LocalSession, metadata: dict[str, Any]) -> list[LocalFile]:
        return [LocalFile(LOG, "log", session.transcript)]

    def commit_boundary(self, rel_path: str, data: bytes) -> int:
        return data.rfind(b"\n") + 1

    def activity(self, rel_path: str, data: bytes) -> int:
        return len(_steps(data)) if rel_path == LOG else 0

    def update_metadata(
        self, metadata: dict[str, Any], rel_path: str, data: bytes
    ) -> dict[str, Any]:
        if rel_path != LOG:
            return metadata
        meta = dict(metadata)
        for step in _steps(data):
            meta["record_count"] = int(meta.get("record_count", 0)) + 1
            created = step.get("created_at")
            if isinstance(created, str):
                meta.setdefault("first_timestamp", created)
                meta["last_timestamp"] = created
        return meta

    def session_metadata(self, session: LocalSession) -> dict[str, Any]:
        """The metadata that is not in the log: the title, the parent of a
        subagent's conversation, and the version of agy."""
        out: dict[str, Any] = {}
        found = self._summaries().get(session.session_id)
        title = found.title if found is not None and found.title else None
        title = title or self._summary(session.session_id).get("Title")
        if isinstance(title, str) and title:
            out["title"] = title[:500]
        parent = self.parent(session.session_id)
        if parent is not None:
            out["links"] = {"parent": parent}
        version = self.harness_version()
        if version:
            out["harness_version"] = version
        return out

    def first_cwd(self, session: LocalSession) -> str | None:
        return self.workspace(session.session_id)

    def is_stub(self, session: LocalSession) -> bool:
        return False

    # --- Tail ----------------------------------------------------------------------

    @staticmethod
    def format_tail(data: bytes, turns: int) -> str:
        """The last `turns` turns of a log, as text: the text of each prompt
        and each response of the agent. `data` can start in the middle of a
        record."""
        steps = _steps(data)
        starts = [i for i, s in enumerate(steps) if s.get("type") == _PROMPT]
        first = starts[-turns] if 0 < turns <= len(starts) else 0
        lines: list[str] = []
        for step in steps[first:]:
            kind = step.get("type")
            if kind == _PROMPT:
                stamp = step.get("created_at")
                head = f"> user ({stamp})" if isinstance(stamp, str) else "> user"
                lines += ["", head, _prompt_text(step)]
            elif kind == _RESPONSE:
                content = step.get("content")
                if isinstance(content, str) and content:
                    lines += ["", content]
        return "\n".join(lines).strip("\n")

    @staticmethod
    def excerpt(transcript: Path) -> str | None:
        """The text of the agent's last response after the last prompt."""
        for step in reversed(_tail_steps(transcript)):
            kind = step.get("type")
            if kind == _PROMPT:
                return None
            content = step.get("content")
            if kind == _RESPONSE and isinstance(content, str) and content.strip():
                if len(content) > MAX_STATUS_EXCERPT:
                    content = content[: MAX_STATUS_EXCERPT - 1] + "…"
                return content
        return None

    @staticmethod
    def user_prompt_at(transcript: Path, index: int) -> bool:
        """True if step `index` of the log is a prompt that the user typed.
        At the first model call of a user turn, the prompt is at
        `initialNumSteps - 1`. A turn that a task, a subagent or a message
        started has no prompt there (P-8 in the agy plugin spec)."""
        if index < 0:
            return False
        for step in reversed(_tail_steps(transcript)):
            found = step.get("step_index")
            if found == index:
                return (
                    step.get("type") == _PROMPT and step.get("source") == _USER_SOURCE
                )
            if isinstance(found, int) and found < index:
                break
        return False

    @staticmethod
    def session_brief(session_id: str) -> str:
        """The brief at the start of a conversation and at the first turn
        of each agy process. See "The session brief" in the follow-ups spec;
        the tools are agy's."""
        return (
            f"[hyperspace] Hyperspace tracks this session ({session_id}). The "
            "user reads the list of open sessions as a backlog of tasks:\n"
            "\n"
            "- One session is one unit of work. Start follow-up work as a new "
            "session. Before you start one, or when you find work that is not "
            "the task of this session, read the skill hyperspace:followups.\n"
            "- When the work of this session is complete (pushed, merged, or "
            "in a PR that does not need this session), and each follow-up has "
            "started, run `hyperspace done --note '<one-line outcome>'`. If a "
            "follow-up failed to start, do not mark the session done.\n"
            "- Before you end a turn to wait for an event, run "
            "`hyperspace status waiting --wake <kind> --note '<what you wait "
            "for>'`. The kind is `local` if the event comes from inside this "
            "agy process (a background task or a subagent), else `message` "
            "(a message, a PR notification). While you wait, do not use "
            "ask_question: it holds the turn open, so wakes and messages "
            "cannot arrive. The skill hyperspace:session-status has the "
            "details."
        )

    @staticmethod
    def prompts(data: bytes) -> int:
        return sum(1 for s in _steps(data) if s.get("type") == _PROMPT)
